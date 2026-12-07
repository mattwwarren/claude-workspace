"""Unit tests for cw.reconcile._shared — reap-policy routing and sentinels.

Reap-proposed emission, per-lane reap_policy resolution, emitted-sentinel
routing, and _apply_sentinel_to_task disposition.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cw.auto_dev_result import (
    BLOCKER_REASON_SCHEMA_VERSION_UNSUPPORTED,
    BLOCKER_REASON_VALIDATION_FAILED,
    AutoDevResult,
    BlockedResult,
    Blocker,
    parse_stdout,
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
    QueueItemStatus,
    ReapPolicy,
    ReapReason,
    Session,
    SessionOrigin,
    SessionStatus,
    Stage,
    TicketTask,
)
from cw.models.usage import SessionUsage, UsageState
from cw.reconcile import (
    _STOPPED_WITHOUT_SENTINEL_REASON,
    _VALIDATION_FAILED_MAX_ATTEMPTS,
    SentinelRouteOutcome,
    _act_on_idle_candidates,
    _apply_sentinel_to_task,
    _detect_idle_candidates,
    _has_terminal_sentinel,
    _route_stopped_without_sentinel,
)
from cw.reconcile._shared import (
    _REAP_ELIGIBLE_DISPOSITIONS_BASE,
    _SENTINEL_STAGE_MISMATCH_REFUSED_REASON,
    TRANSCRIPT_LIVENESS_WINDOW_SECONDS,
    _route_blocked_result_to_task,
    fix_dispatch_row_for_session,
)
from tests._clients_yaml import staged_client, write_clients_yaml
from tests._reconcile_helpers import (
    _auto_config,
    _client_with_lane,
    _make_terminal_payload,
    _mk_headless_daemon_session,
    _mk_session,
    _no_op_salvage_payload,
    _shipped_salvage_payload,
    _stage_complete_payload,
    _state_queue_snapshot,
    _write_salvage_transcript,
    _write_transcript_records,
    call_and_drain,
)
from tests._shared.session_seeding import (
    _make_daemon_session,
    _make_ticket_task,
    _usage,
)


class TestEmitReapProposed:
    """_emit_reap_proposed emits SESSION_REAP_PROPOSED and stamps reap_proposed_at."""

    def test_reap_proposed_emits_event_for_revert_task(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """REVERT_TASK candidate → SESSION_REAP_PROPOSED event emitted, stamped."""
        from cw.reconcile import ProposedAction, ReapCandidate, _emit_reap_proposed

        worktree = tmp_path / "wt-prop-revert"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 1, 1, 0, tzinfo=UTC)

        sess = _mk_headless_daemon_session("prop-revert-1", worktree, started_at)
        state = CwState(sessions=[sess])
        save_state(state)
        save_dev_queue(DevQueueStore(tasks=[]))

        candidate = ReapCandidate(
            session_id="prop-revert-1",
            proposed_action=ProposedAction.REVERT_TASK,
            ticket_id="prop-revert-1",
            elapsed_seconds=3700.0,
            reap_reason=ReapReason.WALL_CLOCK_BUDGET,
        )

        _emit_reap_proposed(state, [candidate], native_live=set(), now=now)

        # Event was emitted
        events = read_events()
        reap_events = [
            e for e in events if e.type == OrchestratorEventType.SESSION_REAP_PROPOSED
        ]
        assert len(reap_events) == 1
        ev = reap_events[0]
        assert ev.payload["session_id"] == "prop-revert-1"
        assert ev.payload["proposed_action"] == "revert_task"
        assert ev.payload["reason"] == "wall_clock_budget"
        assert ev.correlation_id == "prop-revert-1"

        # No transcript file was written for this session — both age fields
        # must fail open to None rather than raising or defaulting to 0 (#1427).
        evidence = ev.payload["evidence"]
        assert evidence["transcript_age_seconds"] is None
        assert evidence["transcript_mtime_age_seconds"] is None

        # Session stamped
        assert sess.reap_proposed_at == now

    def test_reap_proposed_emits_event_for_crash_complete(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """CRASH_COMPLETE candidate → SESSION_REAP_PROPOSED event emitted."""
        from cw.reconcile import ProposedAction, ReapCandidate, _emit_reap_proposed

        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)

        sess = _mk_session("prop-crash-1", "gone-ref")
        sess.origin = SessionOrigin.DAEMON
        sess.name = "client-a/auto-dev/prop-crash-1"
        sess.started_at = started_at
        state = CwState(sessions=[sess])
        save_state(state)
        save_dev_queue(DevQueueStore(tasks=[]))

        candidate = ReapCandidate(
            session_id="prop-crash-1",
            proposed_action=ProposedAction.CRASH_COMPLETE,
            ticket_id="prop-crash-1",
        )

        _emit_reap_proposed(state, [candidate], native_live=set(), now=now)

        events = read_events()
        reap_events = [
            e for e in events if e.type == OrchestratorEventType.SESSION_REAP_PROPOSED
        ]
        assert len(reap_events) == 1
        assert reap_events[0].payload["proposed_action"] == "crash_complete"
        assert sess.reap_proposed_at == now

    def test_reap_proposed_emits_for_park_blocked_on_user(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """PARK_BLOCKED_ON_USER candidate → SESSION_REAP_PROPOSED event emitted."""
        from cw.reconcile import ProposedAction, ReapCandidate, _emit_reap_proposed

        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)

        sess = _mk_session("prop-park-1", "live-ref")
        sess.origin = SessionOrigin.DAEMON
        sess.started_at = started_at
        state = CwState(sessions=[sess])
        save_state(state)
        save_dev_queue(DevQueueStore(tasks=[]))

        candidate = ReapCandidate(
            session_id="prop-park-1",
            proposed_action=ProposedAction.PARK_BLOCKED_ON_USER,
            ticket_id="prop-park-1",
        )

        _emit_reap_proposed(state, [candidate], native_live=set(), now=now)

        events = read_events()
        reap_events = [
            e for e in events if e.type == OrchestratorEventType.SESSION_REAP_PROPOSED
        ]
        assert len(reap_events) == 1
        assert reap_events[0].payload["proposed_action"] == "park_blocked_on_user"

    def test_reap_proposed_stalled_retry_cap_carries_correction_signal_fields(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """STALLED_RETRY_CAP_PARKED reason → payload carries crashed/
        regress_attempts/spawn_error_count (#1625)."""
        from cw.reconcile import ProposedAction, ReapCandidate, _emit_reap_proposed

        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)

        sess = _mk_session("prop-cap-1", "live-ref")
        sess.origin = SessionOrigin.DAEMON
        sess.started_at = started_at
        state = CwState(sessions=[sess])
        save_state(state)
        save_dev_queue(DevQueueStore(tasks=[]))

        candidate = ReapCandidate(
            session_id="prop-cap-1",
            proposed_action=ProposedAction.PARK_BLOCKED_ON_USER,
            ticket_id="prop-cap-1",
            reap_reason=ReapReason.STALLED_RETRY_CAP_PARKED,
            regress_attempts=0,
            spawn_error_count=0,
        )

        _emit_reap_proposed(state, [candidate], native_live=set(), now=now)

        events = read_events()
        reap_events = [
            e for e in events if e.type == OrchestratorEventType.SESSION_REAP_PROPOSED
        ]
        assert len(reap_events) == 1
        payload = reap_events[0].payload
        assert payload["reason"] == "stalled_retry_cap_parked"
        assert payload["crashed"] is False
        assert payload["regress_attempts"] == 0
        assert payload["spawn_error_count"] == 0

    def test_reap_proposed_non_cap_reason_omits_correction_signal_fields(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Non-cap reap_reason → payload does NOT carry crashed/regress_attempts/
        spawn_error_count (negative guard, #1625)."""
        from cw.reconcile import ProposedAction, ReapCandidate, _emit_reap_proposed

        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)

        sess = _mk_session("prop-noncap-1", "live-ref")
        sess.origin = SessionOrigin.DAEMON
        sess.started_at = started_at
        state = CwState(sessions=[sess])
        save_state(state)
        save_dev_queue(DevQueueStore(tasks=[]))

        candidate = ReapCandidate(
            session_id="prop-noncap-1",
            proposed_action=ProposedAction.REVERT_TASK,
            ticket_id="prop-noncap-1",
            reap_reason=ReapReason.WALL_CLOCK_BUDGET,
            regress_attempts=0,
            spawn_error_count=0,
        )

        _emit_reap_proposed(state, [candidate], native_live=set(), now=now)

        events = read_events()
        reap_events = [
            e for e in events if e.type == OrchestratorEventType.SESSION_REAP_PROPOSED
        ]
        assert len(reap_events) == 1
        payload = reap_events[0].payload
        assert payload["reason"] == "wall_clock_budget"
        assert "crashed" not in payload
        assert "regress_attempts" not in payload
        assert "spawn_error_count" not in payload

    def test_reap_proposed_skips_non_reap_actions(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """INCREMENT_COUNTER / SKIP_PARKED candidates → no event emitted."""
        from cw.reconcile import ProposedAction, ReapCandidate, _emit_reap_proposed

        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)

        sess = _mk_session("prop-skip-1", "live-ref")
        sess.started_at = started_at
        state = CwState(sessions=[sess])
        save_state(state)
        save_dev_queue(DevQueueStore(tasks=[]))
        snap = _state_queue_snapshot()

        candidate = ReapCandidate(
            session_id="prop-skip-1",
            proposed_action=ProposedAction.INCREMENT_COUNTER,
            ticket_id="prop-skip-1",
        )

        _emit_reap_proposed(state, [candidate], native_live=set(), now=now)

        assert _state_queue_snapshot() == snap
        assert sess.reap_proposed_at is None

    def test_reap_proposed_dedup_skips_already_stamped(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Session already stamped with reap_proposed_at → no duplicate event."""
        from cw.reconcile import ProposedAction, ReapCandidate, _emit_reap_proposed

        worktree = tmp_path / "wt-prop-dedup"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        first_stamp = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 1, 1, 0, tzinfo=UTC)

        sess = _mk_headless_daemon_session("prop-dedup-1", worktree, started_at)
        sess.reap_proposed_at = first_stamp  # pre-stamped
        state = CwState(sessions=[sess])
        save_state(state)
        save_dev_queue(DevQueueStore(tasks=[]))

        candidate = ReapCandidate(
            session_id="prop-dedup-1",
            proposed_action=ProposedAction.REVERT_TASK,
            ticket_id="prop-dedup-1",
            elapsed_seconds=3700.0,
        )

        _emit_reap_proposed(state, [candidate], native_live=set(), now=now)

        # No event emitted (already proposed)
        events = read_events()
        reap_events = [
            e for e in events if e.type == OrchestratorEventType.SESSION_REAP_PROPOSED
        ]
        assert reap_events == []
        # Stamp NOT overwritten
        assert sess.reap_proposed_at == first_stamp

    def test_reap_proposed_in_roster_sets_in_roster_true(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """When surface_ref is in native_live, evidence.in_roster=True."""
        from cw.reconcile import ProposedAction, ReapCandidate, _emit_reap_proposed

        worktree = tmp_path / "wt-prop-roster"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 1, 1, 0, tzinfo=UTC)

        sess = _mk_headless_daemon_session("prop-roster-1", worktree, started_at)
        state = CwState(sessions=[sess])
        save_state(state)
        save_dev_queue(DevQueueStore(tasks=[]))

        candidate = ReapCandidate(
            session_id="prop-roster-1",
            proposed_action=ProposedAction.REVERT_TASK,
            ticket_id="prop-roster-1",
            elapsed_seconds=3700.0,
        )

        _emit_reap_proposed(
            state,
            [candidate],
            native_live={"fake-short-id"},  # matches sess.surface_ref
            now=now,
        )

        events = read_events()
        reap_events = [
            e for e in events if e.type == OrchestratorEventType.SESSION_REAP_PROPOSED
        ]
        assert len(reap_events) == 1
        assert reap_events[0].payload["evidence"]["in_roster"] is True

    def test_reap_proposed_not_in_roster_sets_in_roster_false(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """When surface_ref not in native_live, evidence.in_roster=False."""
        from cw.reconcile import ProposedAction, ReapCandidate, _emit_reap_proposed

        worktree = tmp_path / "wt-prop-norost"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 1, 1, 0, tzinfo=UTC)

        sess = _mk_headless_daemon_session("prop-norost-1", worktree, started_at)
        state = CwState(sessions=[sess])
        save_state(state)
        save_dev_queue(DevQueueStore(tasks=[]))

        candidate = ReapCandidate(
            session_id="prop-norost-1",
            proposed_action=ProposedAction.REVERT_TASK,
            ticket_id="prop-norost-1",
            elapsed_seconds=3700.0,
        )

        _emit_reap_proposed(state, [candidate], native_live=set(), now=now)

        events = read_events()
        reap_events = [
            e for e in events if e.type == OrchestratorEventType.SESSION_REAP_PROPOSED
        ]
        assert len(reap_events) == 1
        assert reap_events[0].payload["evidence"]["in_roster"] is False

    def test_reap_proposed_empty_candidates_no_writes(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Empty candidates list → no events, no state writes."""
        from cw.reconcile import _emit_reap_proposed

        worktree = tmp_path / "wt-prop-empty"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 1, 1, 0, tzinfo=UTC)

        sess = _mk_headless_daemon_session("prop-empty-1", worktree, started_at)
        state = CwState(sessions=[sess])
        save_state(state)
        save_dev_queue(DevQueueStore(tasks=[]))
        snap = _state_queue_snapshot()

        _emit_reap_proposed(state, [], native_live=set(), now=now)

        assert _state_queue_snapshot() == snap

    def test_reap_proposed_evidence_uses_content_age_not_mtime(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """evidence.transcript_age_seconds reflects content-entry staleness, not
        raw mtime, when a trailing metadata-only record (queue-operation/
        ai-title/mode — no timestamp, no message) bumped the file's mtime after
        the last real turn (#1427).
        """
        from cw.reconcile import ProposedAction, ReapCandidate, _emit_reap_proposed

        home = Path.home()

        worktree = tmp_path / "wt-prop-content-age"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 2, 0, 0, tzinfo=UTC)  # 2h after start
        old_content_ts = now - timedelta(hours=1, minutes=46)  # ~106min old

        transcript = _write_transcript_records(
            home,
            worktree,
            [
                {
                    "type": "user",
                    "timestamp": old_content_ts.isoformat(),
                    "message": {
                        "role": "user",
                        "content": [{"type": "text", "text": "go"}],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": old_content_ts.isoformat(),
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "working"}],
                    },
                },
                # Trailing metadata-only records: no "timestamp", no "message" —
                # these bump the file's mtime without representing live activity.
                {"type": "queue-operation", "op": "dequeue"},
                {"type": "last-prompt", "prompt": "go"},
                {"type": "ai-title", "title": "Fix the thing"},
                {"type": "agent-name", "name": "worker"},
                {"type": "mode", "mode": "default"},
                {"type": "permission-mode", "mode": "acceptEdits"},
            ],
        )
        # Bump mtime to just before `now` — ~221s before, mirrors a fresh-mtime
        # trailing metadata write.
        recent_mtime = (now - timedelta(seconds=221)).timestamp()
        os.utime(transcript, (recent_mtime, recent_mtime))

        sess = _mk_headless_daemon_session("prop-content-age-1", worktree, started_at)
        state = CwState(sessions=[sess])
        save_state(state)
        save_dev_queue(DevQueueStore(tasks=[]))

        candidate = ReapCandidate(
            session_id="prop-content-age-1",
            proposed_action=ProposedAction.REVERT_TASK,
            ticket_id="prop-content-age-1",
            elapsed_seconds=7436.79,
            reap_reason=ReapReason.STALLED_RETRY_CAP_PARKED,
        )

        _emit_reap_proposed(state, [candidate], native_live=set(), now=now)

        events = read_events()
        reap_events = [
            e for e in events if e.type == OrchestratorEventType.SESSION_REAP_PROPOSED
        ]
        assert len(reap_events) == 1
        evidence = reap_events[0].payload["evidence"]

        # Content-aware age: ~106 minutes (6360s), NOT the ~221s mtime age.
        content_age = evidence["transcript_age_seconds"]
        assert content_age is not None
        expected_content_age = (now - old_content_ts).total_seconds()
        assert abs(content_age - expected_content_age) < 5

        # The raw mtime age is still reported, but under the distinct field name.
        mtime_age = evidence["transcript_mtime_age_seconds"]
        assert mtime_age is not None
        assert abs(mtime_age - 221) < 5

        # The two must diverge by orders of magnitude in this fixture, matching
        # the bug report (this assertion documents *why* two fields exist).
        assert content_age > mtime_age * 10

    def test_reap_proposed_evidence_ages_equal_without_trailing_metadata(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """When a transcript has only content-bearing entries (mtime == last
        content timestamp), transcript_age_seconds and
        transcript_mtime_age_seconds must agree — guards against an off-by-`now`
        construction bug in the new field (#1427)."""
        from cw.reconcile import ProposedAction, ReapCandidate, _emit_reap_proposed

        home = Path.home()

        worktree = tmp_path / "wt-prop-no-divergence"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 2, 0, 0, tzinfo=UTC)
        content_ts = now - timedelta(seconds=300)

        transcript = _write_transcript_records(
            home,
            worktree,
            [
                {
                    "type": "user",
                    "timestamp": content_ts.isoformat(),
                    "message": {
                        "role": "user",
                        "content": [{"type": "text", "text": "go"}],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": content_ts.isoformat(),
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "done"}],
                    },
                },
            ],
        )
        mtime = content_ts.timestamp()
        os.utime(transcript, (mtime, mtime))

        sess = _mk_headless_daemon_session("prop-no-divergence-1", worktree, started_at)
        state = CwState(sessions=[sess])
        save_state(state)
        save_dev_queue(DevQueueStore(tasks=[]))

        candidate = ReapCandidate(
            session_id="prop-no-divergence-1",
            proposed_action=ProposedAction.REVERT_TASK,
            ticket_id="prop-no-divergence-1",
            elapsed_seconds=300.0,
            reap_reason=ReapReason.WALL_CLOCK_BUDGET,
        )

        _emit_reap_proposed(state, [candidate], native_live=set(), now=now)

        events = read_events()
        reap_events = [
            e for e in events if e.type == OrchestratorEventType.SESSION_REAP_PROPOSED
        ]
        assert len(reap_events) == 1
        evidence = reap_events[0].payload["evidence"]

        content_age = evidence["transcript_age_seconds"]
        mtime_age = evidence["transcript_mtime_age_seconds"]
        assert content_age is not None
        assert mtime_age is not None
        assert abs(content_age - mtime_age) < 1


# ---------------------------------------------------------------------------
# Per-lane reap_policy tests (GitHub #560)
# ---------------------------------------------------------------------------


class TestResolveReapPolicy:
    """resolve_reap_policy respects lane → global → SIGNAL_ONLY precedence."""

    def test_lane_policy_beats_global(self) -> None:
        """Lane AUTO overrides global SIGNAL_ONLY."""
        from cw.reconcile import ProposedAction, ReapCandidate, resolve_reap_policy

        clients = {
            "client-a": _client_with_lane(
                "client-a", "fast", reap_policy=ReapPolicy.AUTO
            ),
        }
        cfg = OrchestratorConfig(reap_policy=ReapPolicy.SIGNAL_ONLY)
        candidate = ReapCandidate(
            session_id="s1",
            proposed_action=ProposedAction.REVERT_TASK,
            ticket_id="t1",
            lane="fast",
            client="client-a",
        )
        assert resolve_reap_policy(candidate, clients, cfg) is ReapPolicy.AUTO

    def test_global_used_when_lane_not_in_client(self) -> None:
        """Lane name absent from client's lanes → falls back to global."""
        from cw.reconcile import ProposedAction, ReapCandidate, resolve_reap_policy

        clients = {
            "client-a": _client_with_lane(
                "client-a", "slow", reap_policy=ReapPolicy.SIGNAL_ONLY
            ),
        }
        cfg = OrchestratorConfig(reap_policy=ReapPolicy.AUTO)
        candidate = ReapCandidate(
            session_id="s2",
            proposed_action=ProposedAction.REVERT_TASK,
            ticket_id="t2",
            lane="fast",  # not in client's lanes
            client="client-a",
        )
        assert resolve_reap_policy(candidate, clients, cfg) is ReapPolicy.AUTO

    def test_global_used_when_client_not_in_dict(self) -> None:
        """Unknown client → falls back to global."""
        from cw.reconcile import ProposedAction, ReapCandidate, resolve_reap_policy

        clients: dict[str, ClientConfig] = {}
        cfg = OrchestratorConfig(reap_policy=ReapPolicy.AUTO)
        candidate = ReapCandidate(
            session_id="s3",
            proposed_action=ProposedAction.REVERT_TASK,
            ticket_id="t3",
            lane="fast",
            client="unknown-client",
        )
        assert resolve_reap_policy(candidate, clients, cfg) is ReapPolicy.AUTO

    def test_signal_only_failsafe_when_no_client(self) -> None:
        """candidate.client=None + global defaults → SIGNAL_ONLY."""
        from cw.reconcile import ProposedAction, ReapCandidate, resolve_reap_policy

        clients: dict[str, ClientConfig] = {}
        cfg = OrchestratorConfig()  # default: SIGNAL_ONLY
        candidate = ReapCandidate(
            session_id="s4",
            proposed_action=ProposedAction.REVERT_TASK,
            ticket_id="t4",
        )
        assert resolve_reap_policy(candidate, clients, cfg) is ReapPolicy.SIGNAL_ONLY

    def test_default_lane_resolves_via_global(self) -> None:
        """DEFAULT_LANE not in custom lanes → global policy used."""
        from cw.reconcile import ProposedAction, ReapCandidate, resolve_reap_policy

        lane_cfg = _client_with_lane(
            "client-a", "custom-lane", reap_policy=ReapPolicy.SIGNAL_ONLY
        )
        clients = {"client-a": lane_cfg}
        cfg = OrchestratorConfig(reap_policy=ReapPolicy.AUTO)
        candidate = ReapCandidate(
            session_id="s5",
            proposed_action=ProposedAction.REVERT_TASK,
            ticket_id="t5",
            lane=DEFAULT_LANE,
            client="client-a",
        )
        # "default" lane not in client's declared lanes → global AUTO
        assert resolve_reap_policy(candidate, clients, cfg) is ReapPolicy.AUTO


# ---------------------------------------------------------------------------
# Per-lane attempt_ceiling tests (GitHub #1751)
# ---------------------------------------------------------------------------


class TestResolveAttemptCeiling:
    """resolve_attempt_ceiling respects lane → global precedence (#1751).

    Unlike :func:`resolve_reap_policy`, this resolver takes a single
    ``client: ClientConfig | None`` rather than a ``clients`` dict — neither
    real call site (the dispatch claim primitive, the concierge detect
    functions) has a dict of every client at that depth.
    """

    def test_lane_ceiling_beats_global(self) -> None:
        """A lane override wins over a lower global ceiling."""
        from cw.reconcile import resolve_attempt_ceiling

        client = _client_with_lane("client-a", "lane-x", attempt_ceiling=25)
        cfg = OrchestratorConfig(global_attempt_ceiling=10)
        task = _make_ticket_task(
            ticket_id="t1", client="client-a", lane="lane-x", unproductive_attempts=0
        )

        assert resolve_attempt_ceiling(client, task, cfg) == 25

    def test_lane_false_disables_ceiling(self) -> None:
        """``attempt_ceiling: false`` resolves to None (no ceiling at all)."""
        from cw.reconcile import resolve_attempt_ceiling

        client = _client_with_lane("client-a", "lane-x", attempt_ceiling=False)
        cfg = OrchestratorConfig(global_attempt_ceiling=10)
        task = _make_ticket_task(ticket_id="t2", client="client-a", lane="lane-x")

        assert resolve_attempt_ceiling(client, task, cfg) is None

    def test_global_used_when_lane_not_in_client(self) -> None:
        """Lane name absent from the client's lanes → falls back to global."""
        from cw.reconcile import resolve_attempt_ceiling

        client = _client_with_lane("client-a", "other-lane", attempt_ceiling=25)
        cfg = OrchestratorConfig(global_attempt_ceiling=10)
        task = _make_ticket_task(ticket_id="t3", client="client-a", lane="lane-x")

        assert resolve_attempt_ceiling(client, task, cfg) == 10

    def test_global_used_when_client_is_none(self) -> None:
        """Unresolvable client → falls back to global."""
        from cw.reconcile import resolve_attempt_ceiling

        cfg = OrchestratorConfig(global_attempt_ceiling=7)
        task = _make_ticket_task(ticket_id="t4", client="gone", lane="lane-x")

        assert resolve_attempt_ceiling(None, task, cfg) == 7

    def test_default_lane_resolves_via_global(self) -> None:
        """DEFAULT_LANE not in the client's custom lanes → global ceiling used."""
        from cw.reconcile import resolve_attempt_ceiling

        client = _client_with_lane("client-a", "custom-lane", attempt_ceiling=25)
        cfg = OrchestratorConfig(global_attempt_ceiling=10)
        task = _make_ticket_task(ticket_id="t5", client="client-a", lane=DEFAULT_LANE)

        assert resolve_attempt_ceiling(client, task, cfg) == 10


class TestReapProposedPayloadLane:
    """SESSION_REAP_PROPOSED payload includes lane field (GitHub #560)."""

    def test_reap_proposed_payload_includes_lane(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Candidate with lane='fast' → payload has lane='fast'."""
        from cw.reconcile import ProposedAction, ReapCandidate, _emit_reap_proposed

        worktree = tmp_path / "wt-lane-payload"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 1, 1, 0, tzinfo=UTC)

        sess = _mk_headless_daemon_session("lane-payload-1", worktree, started_at)
        state = CwState(sessions=[sess])
        save_state(state)
        save_dev_queue(DevQueueStore(tasks=[]))

        candidate = ReapCandidate(
            session_id="lane-payload-1",
            proposed_action=ProposedAction.REVERT_TASK,
            ticket_id="lane-payload-1",
            elapsed_seconds=3700.0,
            lane="fast",
        )

        _emit_reap_proposed(state, [candidate], native_live=set(), now=now)

        events = read_events()
        reap_events = [
            e for e in events if e.type == OrchestratorEventType.SESSION_REAP_PROPOSED
        ]
        assert len(reap_events) == 1
        assert reap_events[0].payload["lane"] == "fast"

    def test_reap_proposed_default_lane_in_payload(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Candidate with default lane → payload has lane='default'."""
        from cw.reconcile import ProposedAction, ReapCandidate, _emit_reap_proposed

        worktree = tmp_path / "wt-default-lane-payload"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 1, 1, 0, tzinfo=UTC)

        sess = _mk_headless_daemon_session("default-lane-1", worktree, started_at)
        state = CwState(sessions=[sess])
        save_state(state)
        save_dev_queue(DevQueueStore(tasks=[]))

        candidate = ReapCandidate(
            session_id="default-lane-1",
            proposed_action=ProposedAction.REVERT_TASK,
            ticket_id="default-lane-1",
            elapsed_seconds=3700.0,
        )

        _emit_reap_proposed(state, [candidate], native_live=set(), now=now)

        events = read_events()
        reap_events = [
            e for e in events if e.type == OrchestratorEventType.SESSION_REAP_PROPOSED
        ]
        assert len(reap_events) == 1
        assert reap_events[0].payload["lane"] == DEFAULT_LANE


# ---------------------------------------------------------------------------
# GitHub #578 — ROUTE_EMITTED_SENTINEL: reconcile honors emitted-but-unrouted
# sentinels without waiting for signal_stop
# ---------------------------------------------------------------------------


def _run_emitted_sentinel_router(
    state: CwState,
    *,
    now: datetime,
    native_live: set[str],
    config: OrchestratorConfig,
    task_by_ticket: dict[str, TicketTask] | None = None,
) -> None:
    """Drive the emitted-sentinel router's detect + act phases in one call.

    Test-local stand-in for the removed ``flag_silently_idle_daemon_sessions``
    driver: since the process-kill-timeout removal the idle sweep consists of
    exactly these two phases, so detect + act IS the whole sweep.
    """
    resolved = (
        task_by_ticket
        if task_by_ticket is not None
        else {t.ticket_id: t for t in load_dev_queue().tasks}
    )
    candidates = _detect_idle_candidates(
        state,
        now=now,
        native_live=native_live,
        config=config,
        task_by_ticket=resolved,
    )
    call_and_drain(_act_on_idle_candidates, state, candidates, now=now)


class TestRouteEmittedSentinel:
    """The emitted-sentinel router routes a transcript sentinel that
    signal_stop never consumed (GitHub #578)."""

    def test_detect_sentinel_present_routes_before_watchdog(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Sentinel present + last_result None + elapsed >= 300 s
        → ROUTE_EMITTED_SENTINEL, task COMPLETED, session COMPLETED."""
        home = Path.home()
        worktree = tmp_path / "wt-578-detect"
        # 305 s elapsed — past the 300-s unrouted-sentinel check delay.
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 0, 5, 5, tzinfo=UTC)
        assert (now - started_at).total_seconds() >= 300

        sess = _mk_headless_daemon_session("578-detect", worktree, started_at)
        sess.last_result = None
        _write_salvage_transcript(
            home, worktree, "claude-578-uuid-1", _shipped_salvage_payload("578-detect")
        )
        save_state(CwState(sessions=[sess]))
        # B2: apply_staged_decision needs a pipeline to decide COMPLETED vs advance.
        # Ship at FINALIZE (terminal) → COMPLETED; must have clients.yaml on disk.
        write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="578-detect",
                        client="client-a",
                        status=QueueItemStatus.RUNNING,
                        session_id="578-detect",
                        stage=Stage.FINALIZE,  # terminal; shipped here → COMPLETED
                    )
                ]
            )
        )

        mock_daemon = MagicMock()
        with patch(
            "cw.reconcile._deps.get_native_daemon_client", return_value=mock_daemon
        ):
            state = load_state()
            _run_emitted_sentinel_router(
                state,
                now=now,
                native_live={"fake-short-id"},
                config=_auto_config(),
            )

        reloaded = next(s for s in load_state().sessions if s.id == "578-detect")
        assert reloaded.status == SessionStatus.COMPLETED
        assert reloaded.completed_reason == CompletionReason.NORMAL
        assert reloaded.last_result is not None
        assert reloaded.last_result["status"] == "shipped"

        task = next(t for t in load_dev_queue().tasks if t.ticket_id == "578-detect")
        assert task.status == QueueItemStatus.COMPLETED

        mock_daemon.stop.assert_called_once_with("fake-short-id")

    def test_detect_elapsed_under_threshold_no_candidate(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """elapsed < sentinel_unrouted_check_seconds → no ROUTE_EMITTED_SENTINEL
        candidate, sentinel left in transcript for next tick."""
        home = Path.home()
        worktree = tmp_path / "wt-578-under"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 0, 4, 0, tzinfo=UTC)  # 240 s < 300 s threshold
        assert (now - started_at).total_seconds() < 300

        sess = _mk_headless_daemon_session("578-under", worktree, started_at)
        sess.last_result = None
        _write_salvage_transcript(
            home, worktree, "claude-578-uuid-2", _shipped_salvage_payload()
        )
        save_state(CwState(sessions=[sess]))
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="578-under",
                        client="client-a",
                        status=QueueItemStatus.RUNNING,
                        session_id="578-under",
                    )
                ]
            )
        )

        state = load_state()
        _run_emitted_sentinel_router(
            state,
            now=now,
            native_live={"fake-short-id"},
            config=_auto_config(),
        )

        reloaded = next(s for s in load_state().sessions if s.id == "578-under")
        # Session must NOT be completed — too early for the sentinel check.
        assert reloaded.status == SessionStatus.ACTIVE

        task = next(t for t in load_dev_queue().tasks if t.ticket_id == "578-under")
        assert task.status == QueueItemStatus.RUNNING

    def test_detect_last_result_set_skips_double_route(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """session.last_result already set → ROUTE_EMITTED_SENTINEL skipped
        (signal_stop already ran; prevents double-routing)."""
        home = Path.home()
        worktree = tmp_path / "wt-578-dbl"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 0, 5, 5, tzinfo=UTC)

        sess = _mk_headless_daemon_session("578-dbl", worktree, started_at)
        # Simulate: signal_stop already ran and stored last_result.
        sess.last_result = {"status": "shipped"}
        _write_salvage_transcript(
            home, worktree, "claude-578-uuid-3", _shipped_salvage_payload()
        )
        save_state(CwState(sessions=[sess]))
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="578-dbl",
                        client="client-a",
                        status=QueueItemStatus.RUNNING,
                        session_id="578-dbl",
                    )
                ]
            )
        )

        state = load_state()
        _run_emitted_sentinel_router(
            state,
            now=now,
            native_live={"fake-short-id"},
            config=_auto_config(),
        )

        # Session stays ACTIVE — watchdog budget not yet exhausted, no route.
        reloaded = next(s for s in load_state().sessions if s.id == "578-dbl")
        assert reloaded.status == SessionStatus.ACTIVE

        task = next(t for t in load_dev_queue().tasks if t.ticket_id == "578-dbl")
        assert task.status == QueueItemStatus.RUNNING

    def test_detect_live_session_with_sentinel_routes_not_crash_complete(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Live-roster session + sentinel → ROUTE_EMITTED_SENTINEL, NOT a crash path.
        Session ends COMPLETED/NORMAL (not TIMED_OUT)."""
        home = Path.home()
        worktree = tmp_path / "wt-578-live"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 0, 5, 5, tzinfo=UTC)

        sess = _mk_headless_daemon_session("578-live", worktree, started_at)
        sess.last_result = None
        _write_salvage_transcript(
            home,
            worktree,
            "claude-578-uuid-4",
            {**_no_op_salvage_payload(), "ticket_id": "578-live"},
        )
        save_state(CwState(sessions=[sess]))
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="578-live",
                        client="client-a",
                        status=QueueItemStatus.RUNNING,
                        session_id="578-live",
                    )
                ]
            )
        )

        mock_daemon = MagicMock()
        with patch(
            "cw.reconcile._deps.get_native_daemon_client", return_value=mock_daemon
        ):
            state = load_state()
            _run_emitted_sentinel_router(
                state,
                now=now,
                native_live={"fake-short-id"},
                config=_auto_config(),
            )

        reloaded = next(s for s in load_state().sessions if s.id == "578-live")
        assert reloaded.status == SessionStatus.COMPLETED
        assert reloaded.completed_reason == CompletionReason.NORMAL
        assert reloaded.last_result is not None
        assert reloaded.last_result["status"] == "no_op"

        task = next(t for t in load_dev_queue().tasks if t.ticket_id == "578-live")
        assert task.status == QueueItemStatus.COMPLETED

    def test_act_blocked_provider_overload_routes_to_pending(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Sentinel status=blocked + blocker.reason=provider_overload → task
        reverts to PENDING, same stage (#1948). retry_eligible=False is set
        deliberately -- proves routing keys off blocker.reason alone, not
        retry_eligible, even when the latter is present-and-false."""
        home = Path.home()
        worktree = tmp_path / "wt-578-retry"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 0, 5, 5, tzinfo=UTC)

        sess = _mk_headless_daemon_session("578-retry", worktree, started_at)
        sess.last_result = None

        blocked_retry_payload: dict[str, Any] = {
            "schema_version": 4,
            "ticket_id": "578-retry",
            "status": "blocked",
            "stage_reached": "stage2_impl",
            "scope": {
                "tier": "small",
                "files": 0,
                "lines_estimate": 0,
                "lines_actual": 42,
                "forbidden_touched": False,
            },
            "plan_source": "generated",
            "branch": None,
            "worktree_path": None,
            "fork_point_sha": None,
            "commits": [],
            "pr": None,
            "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
            "health": {
                "lowest_agent_confidence": "LOW",
                "any_incomplete_risk": True,
                "shortcuts": [],
                "recommendation": "EXIT_FOR_HUMAN_REVIEW",
                "downgrade_applied": False,
                "fix_loop_escalated": False,
            },
            "friction_highlights": [],
            "blocker": {
                "stage": "stage2_impl",
                "reason": "provider_overload",
                "retry_eligible": False,
                "details": "API Error: 529 Overloaded",
                "next_actions": ["redispatch_ticket"],
            },
            "next_actions": ["redispatch_ticket"],
        }
        _write_salvage_transcript(
            home, worktree, "claude-578-uuid-5", blocked_retry_payload
        )
        save_state(CwState(sessions=[sess]))
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="578-retry",
                        client="client-a",
                        status=QueueItemStatus.RUNNING,
                        session_id="578-retry",
                        stage=Stage.IMPL,
                    )
                ]
            )
        )

        mock_daemon = MagicMock()
        with patch(
            "cw.reconcile._deps.get_native_daemon_client", return_value=mock_daemon
        ):
            state = load_state()
            _run_emitted_sentinel_router(
                state,
                now=now,
                native_live={"fake-short-id"},
                config=_auto_config(),
            )

        task = next(t for t in load_dev_queue().tasks if t.ticket_id == "578-retry")
        assert task.status == QueueItemStatus.PENDING
        assert task.session_id is None
        assert task.stage == Stage.IMPL
        assert task.regress_attempts == 0

    def test_act_signal_only_does_not_gate_route_emitted_sentinel(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """signal_only policy does NOT block ROUTE_EMITTED_SENTINEL — routing an
        emitted sentinel is constructive, not a destructive reap."""
        home = Path.home()
        worktree = tmp_path / "wt-578-sigonly"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 0, 5, 5, tzinfo=UTC)

        sess = _mk_headless_daemon_session("578-sigonly", worktree, started_at)
        sess.last_result = None
        _write_salvage_transcript(
            home, worktree, "claude-578-uuid-6", _shipped_salvage_payload("578-sigonly")
        )
        save_state(CwState(sessions=[sess]))
        # B2: apply_staged_decision needs a pipeline to decide COMPLETED vs advance.
        # Ship at FINALIZE (terminal) → COMPLETED; must have clients.yaml on disk.
        write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="578-sigonly",
                        client="client-a",
                        status=QueueItemStatus.RUNNING,
                        session_id="578-sigonly",
                        stage=Stage.FINALIZE,  # terminal; shipped here → COMPLETED
                    )
                ]
            )
        )

        mock_daemon = MagicMock()
        with patch(
            "cw.reconcile._deps.get_native_daemon_client", return_value=mock_daemon
        ):
            state = load_state()
            # signal_only policy — normally gates reaps.
            _run_emitted_sentinel_router(
                state,
                now=now,
                native_live={"fake-short-id"},
                config=OrchestratorConfig(reap_policy=ReapPolicy.SIGNAL_ONLY),
            )

        reloaded = next(s for s in load_state().sessions if s.id == "578-sigonly")
        # ROUTE_EMITTED_SENTINEL is exempt from signal_only → session COMPLETED.
        assert reloaded.status == SessionStatus.COMPLETED
        task = next(t for t in load_dev_queue().tasks if t.ticket_id == "578-sigonly")
        assert task.status == QueueItemStatus.COMPLETED

    def test_act_session_completed_event_emitted(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """ROUTE_EMITTED_SENTINEL emits a SESSION_COMPLETED event."""
        home = Path.home()
        worktree = tmp_path / "wt-578-event"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 0, 5, 5, tzinfo=UTC)

        sess = _mk_headless_daemon_session("578-event", worktree, started_at)
        sess.last_result = None
        _write_salvage_transcript(
            home, worktree, "claude-578-uuid-7", _shipped_salvage_payload("578-event")
        )
        save_state(CwState(sessions=[sess]))
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="578-event",
                        client="client-a",
                        status=QueueItemStatus.RUNNING,
                        session_id="578-event",
                        # Matches _shipped_salvage_payload()'s stage_reached
                        # ("stage5_post_create") so the #1019/#1031
                        # stage-match guard accepts the route.
                        stage=Stage.FINALIZE,
                    )
                ]
            )
        )

        mock_daemon = MagicMock()
        with patch(
            "cw.reconcile._deps.get_native_daemon_client", return_value=mock_daemon
        ):
            state = load_state()
            _run_emitted_sentinel_router(
                state,
                now=now,
                native_live={"fake-short-id"},
                config=_auto_config(),
            )

        events = read_events(
            consumer="test-578-event",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert len(events) == 1
        payload = events[0].payload
        assert payload["session_id"] == "578-event"
        assert payload["status"] == "shipped"
        assert payload["salvaged"] is True
        assert payload["crashed"] is False

    def test_review_pending_approval_sentinel_routes_blocked_on_user(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Regression: review_pending_approval-shaped sentinel emitted without
        signal_stop routes task to BLOCKED_ON_USER (PAUSED_FOR_USER_INPUT path),
        not stuck as RUNNING indefinitely. See #633."""
        home = Path.home()
        worktree = tmp_path / "wt-578-rpa"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 1, 0, 5, 5, tzinfo=UTC)

        ticket_id = "578-rpa"
        sess = _mk_headless_daemon_session(ticket_id, worktree, started_at)
        sess.last_result = None
        payload = _make_terminal_payload("review_pending_approval", ticket_id)
        _write_salvage_transcript(home, worktree, "claude-578-uuid-8", payload)
        save_state(CwState(sessions=[sess]))
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id=ticket_id,
                        client="client-a",
                        status=QueueItemStatus.RUNNING,
                        session_id=ticket_id,
                        # stage_reached=stage3_review in the payload above must
                        # match the seeded task's stage -- otherwise #1019's
                        # stage-mismatch guard refuses to route it (a task at
                        # the default Stage.PLAN could never realistically
                        # emit a review-stage sentinel).
                        stage=Stage.REVIEW,
                    )
                ]
            )
        )

        mock_daemon = MagicMock()
        with patch(
            "cw.reconcile._deps.get_native_daemon_client", return_value=mock_daemon
        ):
            state = load_state()
            _run_emitted_sentinel_router(
                state,
                now=now,
                native_live={"fake-short-id"},
                config=_auto_config(),
            )

        reloaded = next(s for s in load_state().sessions if s.id == ticket_id)
        assert reloaded.status == SessionStatus.COMPLETED
        assert reloaded.last_result is not None
        assert reloaded.last_result["status"] == "review_pending_approval"

        task = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        # review_pending_approval is in PAUSED_FOR_USER_INPUT_STATUSES (#633).
        assert task.status == QueueItemStatus.BLOCKED_ON_USER

    def test_route_emitted_sentinel_refusal_stops_refiring(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """GitHub #1149: a stage-mismatch refusal stamps a paused_status-only
        marker on session.last_result AND persists it, so the doomed candidate
        is not re-proposed on a subsequent tick (extends #1031's non-orphan
        guard with the actual anti-refiring fix).

        Same shape as ``test_idle_stage_mismatch_does_not_orphan_task_or_
        complete_session`` (task row already advanced past the sentinel's
        stage_reached), but drives the full ``flag_silently_idle_daemon_
        sessions`` act phase end-to-end, then reloads from disk to prove the
        marker survived. This exercises the #1149 save-gate fix: on a
        pure-refusal tick the ``accepted`` routed-sentinel list is empty, so
        ``has_dispositions`` is False; without ``_apply_idle_routed_mutations``
        signalling that it mutated session state, ``_act_on_idle_candidates``
        would skip ``save_state`` and lose the marker, and the candidate would
        re-fire on the next (fresh ``load_state``) tick forever.
        """
        from cw.reconcile import ProposedAction, _detect_idle_candidates

        home = Path.home()
        worktree = tmp_path / "wt-1149-refusal"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = started_at + timedelta(seconds=400)

        sess = _mk_headless_daemon_session("1149-refusal", worktree, started_at)
        sess.last_result = None  # sentinel NOT yet consumed -> ROUTE_EMITTED eligible
        payload = _stage_complete_payload()  # stage_reached="stage2_impl" (IMPL)
        payload["ticket_id"] = "1149-refusal"
        _write_salvage_transcript(home, worktree, "claude-1149-refusal", payload)
        state = CwState(sessions=[sess])
        save_state(state)
        write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
        task = TicketTask(
            ticket_id="1149-refusal",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="1149-refusal",
            # Row already advanced past IMPL by the time this stale IMPL-leg
            # sentinel is discovered -- the #986 shape.
            stage=Stage.REVIEW,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        mock_daemon = MagicMock()
        with patch(
            "cw.reconcile._deps.get_native_daemon_client", return_value=mock_daemon
        ):
            _run_emitted_sentinel_router(
                state,
                now=now,
                native_live={"fake-short-id"},
                config=_auto_config(),
                task_by_ticket={"1149-refusal": task},
            )

        # Refusal must not complete the still-alive surface, and the marker must
        # be PERSISTED (the #1149 save-gate fix) so the next fresh-load tick sees
        # it. Read back from disk, not the in-memory object.
        mock_daemon.stop.assert_not_called()
        reloaded_state = load_state()
        reloaded = next(s for s in reloaded_state.sessions if s.id == "1149-refusal")
        assert reloaded.status != SessionStatus.COMPLETED
        assert reloaded.last_result == {
            "paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON
        }
        task_after = next(
            t for t in load_dev_queue().tasks if t.ticket_id == "1149-refusal"
        )
        assert task_after.stage == Stage.REVIEW
        assert task_after.status == QueueItemStatus.RUNNING

        # Second tick over the reloaded (marked) session: the marker flips
        # `last_result is None` false, so the ROUTE_EMITTED_SENTINEL candidate is
        # not re-proposed -- the refusal loop is broken.
        candidates_2 = _detect_idle_candidates(
            reloaded_state,
            now=now + timedelta(seconds=1),
            native_live={"fake-short-id"},
            config=_auto_config(),
            task_by_ticket={"1149-refusal": task_after},
        )
        assert all(
            c.proposed_action != ProposedAction.ROUTE_EMITTED_SENTINEL
            for c in candidates_2
        )

    def test_route_emitted_sentinel_refusal_marker_is_not_terminal_sentinel(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """The #1149 refusal marker carries no "status" key, so
        _has_terminal_sentinel stays False -- the session is not mistaken for
        genuinely terminal and the ordinary idle-stall machinery still runs."""
        from cw.reconcile import _detect_idle_candidates
        from cw.reconcile.idle import _apply_idle_routed_mutations

        home = Path.home()
        worktree = tmp_path / "wt-1149-not-terminal"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = started_at + timedelta(seconds=400)

        sess = _mk_headless_daemon_session("1149-not-terminal", worktree, started_at)
        sess.last_result = None
        payload = _stage_complete_payload()
        payload["ticket_id"] = "1149-not-terminal"
        _write_salvage_transcript(home, worktree, "claude-1149-nt", payload)
        state = CwState(sessions=[sess])
        save_state(state)
        write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
        task = TicketTask(
            ticket_id="1149-not-terminal",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="1149-not-terminal",
            stage=Stage.REVIEW,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        candidates = _detect_idle_candidates(
            state,
            now=now,
            native_live={"fake-short-id"},
            config=_auto_config(),
            task_by_ticket={"1149-not-terminal": task},
        )
        session_by_id = {s.id: s for s in state.sessions}
        _apply_idle_routed_mutations(session_by_id, candidates, now=now)

        reloaded = session_by_id["1149-not-terminal"]
        assert reloaded.last_result == {
            "paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON
        }
        assert _has_terminal_sentinel(reloaded) is False

    def test_idle_later_stage_sentinel_routes_forward_instead_of_looping(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """GitHub #1149 R1, idle.py wiring: a later-stage sentinel (a legitimate
        self-escalation the row hasn't caught up to) routes forward via the
        shared staged-advance authority through the full alive-idle sweep
        (flag_silently_idle_daemon_sessions -> _detect_idle_candidates ->
        _apply_idle_routed_mutations) -- it does NOT hit the #1149 R4 refusal
        branch, so no paused_status marker is stamped and the session
        completes normally. Mirrors
        test_phantom_later_stage_sentinel_routes_forward_instead_of_looping's
        coverage for the idle-sweep call path, which was previously untested.
        """
        home = Path.home()
        worktree = tmp_path / "wt-1149-idle-later"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = started_at + timedelta(seconds=400)

        sess = _mk_headless_daemon_session("1149-idle-later", worktree, started_at)
        sess.last_result = None  # sentinel NOT yet consumed -> ROUTE_EMITTED eligible
        payload = _stage_complete_payload()
        payload["ticket_id"] = "1149-idle-later"
        payload["status"] = "blocked"
        payload["stage_reached"] = "stage4b_pr_create"  # FINALIZE
        payload["blocker"] = {
            "stage": "stage4b_pr_create",
            "reason": "merge_gate_failed",
            "retry_eligible": False,
            "details": "self-escalated",
            "next_actions": [],
        }
        _write_salvage_transcript(home, worktree, "claude-1149-idle-later", payload)
        state = CwState(sessions=[sess])
        save_state(state)
        write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
        task = TicketTask(
            ticket_id="1149-idle-later",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="1149-idle-later",
            # IMPL is EARLIER than the sentinel's mapped FINALIZE stage ->
            # "later" position: a legitimate self-escalation, walked forward.
            stage=Stage.IMPL,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        mock_daemon = MagicMock()
        with patch(
            "cw.reconcile._deps.get_native_daemon_client", return_value=mock_daemon
        ):
            _run_emitted_sentinel_router(
                state,
                now=now,
                native_live={"fake-short-id"},
                config=_auto_config(),
                task_by_ticket={"1149-idle-later": task},
            )

        reloaded = next(s for s in load_state().sessions if s.id == "1149-idle-later")
        assert reloaded.status == SessionStatus.COMPLETED
        assert reloaded.completed_reason == CompletionReason.NORMAL
        assert reloaded.last_result is not None
        assert reloaded.last_result.get("paused_status") is None
        mock_daemon.stop.assert_called_once_with("fake-short-id")

        task_after = next(
            t for t in load_dev_queue().tasks if t.ticket_id == "1149-idle-later"
        )
        # Walk IMPL -> REVIEW -> FINALIZE, then Rule 5 routes the blocked
        # status at the landed FINALIZE stage.
        assert task_after.stage == Stage.FINALIZE
        assert task_after.status == QueueItemStatus.BLOCKED_ON_USER

    def test_idle_routed_mutations_completes_on_task_already_terminal(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """GitHub #2140: when the dev-queue task was already raced to a
        genuinely terminal status (COMPLETED/FAILED/CANCELLED) by a concurrent
        caller before this tick's lookup ran, ``_apply_sentinel_to_task``
        reports ``routed=False, task_already_terminal=True`` -- the session
        must be completed through the RFC 0012 door (``emit_result_on``)
        instead of stamping the stage-mismatch refusal marker over a race
        that was already resolved elsewhere (which would silently orphan the
        session forever, per the ticket's investigation finding)."""
        from cw.models import LastResultSource
        from cw.reconcile import ProposedAction, ReapCandidate
        from cw.reconcile.idle import _apply_idle_routed_mutations

        worktree = tmp_path / "wt-2140-idle-terminal"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = started_at + timedelta(seconds=400)

        sess = _mk_headless_daemon_session("2140-idle-terminal", worktree, started_at)
        sess.last_result = None  # sentinel NOT yet consumed
        state = CwState(sessions=[sess])
        save_state(state)
        write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
        task = TicketTask(
            ticket_id="2140-idle-terminal",
            client="client-a",
            status=QueueItemStatus.COMPLETED,
            session_id="2140-idle-terminal",
            stage=Stage.FINALIZE,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        payload = _stage_complete_payload()
        payload["ticket_id"] = "2140-idle-terminal"
        routed_sentinel = AutoDevResult.model_validate(payload)
        candidate = ReapCandidate(
            session_id="2140-idle-terminal",
            proposed_action=ProposedAction.ROUTE_EMITTED_SENTINEL,
            ticket_id="2140-idle-terminal",
            routed_sentinel=routed_sentinel,
            salvage_csid="csid-2140-idle-terminal",
        )

        session_by_id = {s.id: s for s in state.sessions}
        accepted, state_mutated = _apply_idle_routed_mutations(
            session_by_id, [candidate], now=now
        )

        assert accepted == [candidate]
        assert state_mutated is True
        session = session_by_id["2140-idle-terminal"]
        assert session.status == SessionStatus.COMPLETED
        assert session.last_result == routed_sentinel.model_dump(mode="json")
        assert session.last_result_source == LastResultSource.SALVAGE_TRANSCRIPT

        # The already-terminal task row is untouched -- this arm never writes
        # to the dev queue, only to the session.
        task_after = next(
            t for t in load_dev_queue().tasks if t.ticket_id == "2140-idle-terminal"
        )
        assert task_after.status == QueueItemStatus.COMPLETED
        assert task_after.session_id == "2140-idle-terminal"

    def test_idle_routed_mutations_terminal_refusal_preserves_existing_result(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """GitHub #2140: a ``task_already_terminal`` race must still respect
        first-writer-wins -- if another authority already recorded a terminal
        ``last_result`` on this session, the door refuses and the foreign
        value/source survive byte-identical. Proves the new arm actually
        routes through ``emit_result_on`` rather than falling through to the
        raw ``session.last_result = ...`` assignment (#2206, out of scope),
        which would clobber the foreign value."""
        from cw.models import LastResultSource
        from cw.reconcile import ProposedAction, ReapCandidate
        from cw.reconcile.idle import _apply_idle_routed_mutations

        worktree = tmp_path / "wt-2140-idle-terminal-refused"
        started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        now = started_at + timedelta(seconds=400)

        sess = _mk_headless_daemon_session(
            "2140-idle-terminal-refused", worktree, started_at
        )
        foreign = {"status": "shipped", "foreign_authority": True}
        sess.last_result = foreign
        sess.last_result_source = LastResultSource.STOP_HOOK_HARVEST
        state = CwState(sessions=[sess])
        save_state(state)
        write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
        task = TicketTask(
            ticket_id="2140-idle-terminal-refused",
            client="client-a",
            status=QueueItemStatus.COMPLETED,
            session_id="2140-idle-terminal-refused",
            stage=Stage.FINALIZE,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        payload = _stage_complete_payload()
        payload["ticket_id"] = "2140-idle-terminal-refused"
        routed_sentinel = AutoDevResult.model_validate(payload)
        candidate = ReapCandidate(
            session_id="2140-idle-terminal-refused",
            proposed_action=ProposedAction.ROUTE_EMITTED_SENTINEL,
            ticket_id="2140-idle-terminal-refused",
            routed_sentinel=routed_sentinel,
            salvage_csid="csid-2140-idle-terminal-refused",
        )

        session_by_id = {s.id: s for s in state.sessions}
        accepted, state_mutated = _apply_idle_routed_mutations(
            session_by_id, [candidate], now=now
        )

        assert accepted == []
        # emit_result_on() leaves `session` byte-identical on refusal -- no new
        # state for this tick to persist, unlike the stage-mismatch stamp arm.
        assert state_mutated is False
        session = session_by_id["2140-idle-terminal-refused"]
        assert session.status != SessionStatus.COMPLETED
        assert session.last_result == foreign
        assert session.last_result_source == LastResultSource.STOP_HOOK_HARVEST


# ---------------------------------------------------------------------------
# _apply_sentinel_to_task — staged advance tests (GitHub issue #698)
# Regression coverage for the reconcile path that was unreachable in B2:
# a plan_pending_approval sentinel with small scope must advance PLAN→IMPL
# via _apply_sentinel_to_task, not fall through to BLOCKED_ON_USER via the
# stale monolith mapping.
# ---------------------------------------------------------------------------


def _plan_pending_approval_sentinel(
    ticket_id: str, scope_tier: str | None
) -> AutoDevResult:
    """Build a valid AutoDevResult for status=plan_pending_approval at stage1_plan.

    Reproduces the real #663 dogfood sentinel: PLAN stage exits before impl
    so lines_actual=None and scope.tier may be None (B2 pre-impl exempt rule).
    """
    return AutoDevResult.model_validate(
        {
            "schema_version": 4,
            "ticket_id": ticket_id,
            "status": "plan_pending_approval",
            "stage_reached": "stage1_plan",
            "scope": {
                "tier": scope_tier,
                "files": 4,
                "lines_estimate": 120,
                "lines_actual": None,
                "forbidden_touched": False,
            },
            "plan_source": "github_issue_existing",
            "branch": None,
            "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
            "health": {
                # None allowed pre-impl (§3.3 scope.tier/confidence exemption)
                "lowest_agent_confidence": None,
                "any_incomplete_risk": False,
                "shortcuts": [],
                "recommendation": "PROCEED",
                "downgrade_applied": False,
            },
            "next_actions": ["user_approve_plan"],
        }
    )


class TestApplySentinelToTaskStagedAdvance:
    """Regression tests for GitHub #698: _apply_sentinel_to_task must use the
    staged advance decision (apply_staged_decision) rather than the stale
    monolith mapping that predates B2.
    """

    def test_plan_pending_approval_small_scope_advances_plan_to_impl(
        self,
        tmp_config_dir: Path,
    ) -> None:
        """plan_pending_approval + scope.tier='small' → PENDING at IMPL stage.

        This is the exact production failure from #698: the monolith path
        routed this sentinel to BLOCKED_ON_USER; the staged path auto-advances.
        """
        client_name = "staged-client"
        write_clients_yaml(staged_client(client_name, sentinel_mismatch_veto=True))

        ticket_id = "GH-698-small"
        session_id = "sess-698-small"
        session = _make_daemon_session(id=session_id, worktree_path=None)

        task = TicketTask(
            ticket_id=ticket_id,
            client=client_name,
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.PLAN,
            scope_hint="small",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        sentinel = _plan_pending_approval_sentinel(ticket_id, scope_tier="small")
        _apply_sentinel_to_task(ticket_id, session, sentinel)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.PENDING, (
            f"expected PENDING (staged advance), got {t.status!r} — "
            "monolith mapping was BLOCKED_ON_USER (#698)"
        )
        assert t.stage == Stage.IMPL, (
            f"expected stage=IMPL after PLAN→IMPL advance, got {t.stage!r}"
        )

    def test_status_unknown_blocked_does_not_complete_task(
        self,
        tmp_config_dir: Path,
    ) -> None:
        """#750: an unknown-status sentinel must NOT be marked COMPLETED.

        A worker that emitted status='proceed' (not a valid Status) parses to a
        BlockedResult(status_unknown). The old `else → COMPLETED` fallback
        silently marked the ticket shipped despite no branch/PR (the #728 loss).
        It must route to FAILED — never claim false success. #2405: the
        catch-all shares the attempt cap, so FAILED is pinned at the cap.
        """
        client_name = "staged-client"
        write_clients_yaml(staged_client(client_name, sentinel_mismatch_veto=True))
        ticket_id = "GH-750"
        session_id = "sess-750"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        task = TicketTask(
            ticket_id=ticket_id,
            client=client_name,
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.PLAN,
            attempts=_VALIDATION_FAILED_MAX_ATTEMPTS,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        sentinel = parse_stdout(
            "<<<AUTO_DEV_RESULT\n"
            '{"schema_version": 4, "ticket_id": "GH-750", "status": "proceed"}\n'
            "AUTO_DEV_RESULT>>>"
        )
        assert isinstance(sentinel, BlockedResult)
        assert sentinel.blocker.reason == "status_unknown"

        _apply_sentinel_to_task(ticket_id, session, sentinel)

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.FAILED, (
            f"unknown-status sentinel must not COMPLETE (silent false-ship); "
            f"got {t.status!r}"
        )

    def test_plan_pending_approval_null_tier_scope_hint_small_advances(
        self,
        tmp_config_dir: Path,
    ) -> None:
        """plan_pending_approval + scope.tier=None + scope_hint='small' → IMPL.

        Reproduces the #663 dogfood shape: real PLAN sentinels emit tier=None
        (lines_actual unknown pre-impl). The #696 scope_hint fallback must
        reach production via the reconcile path, not just the consume path.
        """
        client_name = "staged-client"
        write_clients_yaml(staged_client(client_name, sentinel_mismatch_veto=True))

        ticket_id = "GH-698-null-tier"
        session_id = "sess-698-null-tier"
        session = _make_daemon_session(id=session_id, worktree_path=None)

        task = TicketTask(
            ticket_id=ticket_id,
            client=client_name,
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.PLAN,
            scope_hint="small",  # fallback tier source per #696
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        sentinel = _plan_pending_approval_sentinel(ticket_id, scope_tier=None)
        _apply_sentinel_to_task(ticket_id, session, sentinel)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.IMPL

    def test_plan_pending_approval_large_scope_blocks(
        self,
        tmp_config_dir: Path,
    ) -> None:
        """plan_pending_approval + scope.tier='large' → BLOCKED_ON_USER (gate)."""
        client_name = "staged-client"
        write_clients_yaml(staged_client(client_name, sentinel_mismatch_veto=True))

        ticket_id = "GH-698-large"
        session_id = "sess-698-large"
        session = _make_daemon_session(id=session_id, worktree_path=None)

        task = TicketTask(
            ticket_id=ticket_id,
            client=client_name,
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.PLAN,
            scope_hint="large",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        sentinel = _plan_pending_approval_sentinel(ticket_id, scope_tier="large")
        _apply_sentinel_to_task(ticket_id, session, sentinel)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_apply_sentinel_to_task_earlier_stage_blocked_now_routes(
        self,
        tmp_config_dir: Path,
    ) -> None:
        """GitHub #1676: an earlier-stage 'blocked' sentinel (non-advance-claim)
        now routes end-to-end through _apply_sentinel_to_task instead of being
        refused as an #1019/#986 stage-mismatch replay.

        Task sits at IMPL; the sentinel reports 'blocked' at stage1_plan
        (PLAN, earlier than IMPL) -- a legitimate "could not reach the
        dispatched stage" report, not a same-session replay, since 'blocked'
        is not in STAGE_SUCCESS_STATUSES.
        """
        client_name = "staged-client"
        write_clients_yaml(staged_client(client_name, sentinel_mismatch_veto=True))

        ticket_id = "GH-1676-earlier-blocked"
        session_id = "sess-1676-earlier-blocked"
        session = _make_daemon_session(id=session_id, worktree_path=None)

        task = TicketTask(
            ticket_id=ticket_id,
            client=client_name,
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.IMPL,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        sentinel = AutoDevResult.model_validate(
            _blocked_autodev_payload(
                ticket_id,
                stage_reached="stage1_plan",
                scope={
                    "tier": None,
                    "files": 4,
                    "lines_estimate": 120,
                    "lines_actual": None,
                    "forbidden_touched": False,
                },
                blocker={"stage": "s1_plan", "reason": "plan_missing"},
            )
        )

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome.routed is True
        assert outcome.stage_refused is False
        assert outcome.refused_stage is None
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.blocked_reason == "plan_missing"


class TestRouteStoppedWithoutSentinel:
    """``_route_stopped_without_sentinel`` — the #2135 abandoned-exit park.

    Evidence-driven and non-destructive: the dev-queue row moves RUNNING →
    BLOCKED_ON_USER with the new disposition, keeps its ``session_id`` (so the
    #918 late-sentinel rescue can still re-find it), and is charged no
    unproductive attempt. The session itself is never touched here.
    """

    TICKET = "T-2135"

    def _park(
        self,
        *,
        status: QueueItemStatus = QueueItemStatus.RUNNING,
        disposition: str | None = None,
        task_session_id: str | None = "sess-2135",
        session_id: str = "sess-2135",
        lane: str = "lane-b",
    ) -> Session:
        session = _make_daemon_session(
            id=session_id,
            name=f"test-client/auto-dev/{self.TICKET}",
            client="test-client",
            lane=lane,
            claude_session_id="claude-uuid-2135",
        )
        task = _make_ticket_task(
            ticket_id=self.TICKET,
            client="test-client",
            status=status,
            disposition=disposition,
            session_id=task_session_id,
            unproductive_attempts=2,
            lane=lane,
            stage=Stage.PLAN,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        _route_stopped_without_sentinel(self.TICKET, session)
        return session

    @staticmethod
    def _events_of(event_type: OrchestratorEventType, consumer: str) -> list[Any]:
        return [
            e
            for e in read_events(consumer=consumer, event_types=[event_type])
            if e.correlation_id == TestRouteStoppedWithoutSentinel.TICKET
        ]

    def test_running_task_parks_blocked_on_user(self, tmp_config_dir: Path) -> None:
        session = self._park()

        task = next(t for t in load_dev_queue().tasks if t.ticket_id == self.TICKET)
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == _STOPPED_WITHOUT_SENTINEL_REASON
        assert task.disposition == "stopped_without_sentinel"
        assert task.blocked_reason is None
        assert task.session_id == session.id
        # The park post is positive evidence of progress: no charge.
        assert task.unproductive_attempts == 2

    def test_task_transition_event_records_the_uncharged_running_exit(
        self, tmp_config_dir: Path
    ) -> None:
        session = self._park()

        transitions = self._events_of(
            OrchestratorEventType.TASK_TRANSITION, "t-2135-transition"
        )
        assert len(transitions) == 1
        payload = transitions[0].payload
        assert payload["old_status"] == "running"
        assert payload["new_status"] == "blocked_on_user"
        assert payload["disposition"] == _STOPPED_WITHOUT_SENTINEL_REASON
        assert payload["blocked_reason"] is None
        assert payload["session_id"] == session.id
        assert payload["unproductive_attempts"] == 2
        assert payload["unproductive_charge"] is False

    def test_transition_is_emitted_before_the_attention_event(
        self, tmp_config_dir: Path
    ) -> None:
        """Ordering is load-bearing: transition inside the lock, attention after."""
        self._park()

        ordered = [
            e.type
            for e in read_events(
                consumer="t-2135-order",
                event_types=[
                    OrchestratorEventType.TASK_TRANSITION,
                    OrchestratorEventType.SESSION_NEEDS_ATTENTION,
                ],
            )
            if e.correlation_id == self.TICKET
        ]
        assert ordered == [
            OrchestratorEventType.TASK_TRANSITION,
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        ]

    def test_attention_payload_carries_the_canonical_nine_fields(
        self, tmp_config_dir: Path
    ) -> None:
        session = self._park()

        attention = self._events_of(
            OrchestratorEventType.SESSION_NEEDS_ATTENTION, "t-2135-attention"
        )
        assert len(attention) == 1
        payload = attention[0].payload
        assert set(payload) == {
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
        assert payload["session_id"] == session.id
        assert payload["session_name"] == session.name
        assert payload["client"] == "test-client"
        assert payload["ticket_id"] == self.TICKET
        assert payload["claude_session_id"] == "claude-uuid-2135"
        assert payload["paused_status"] == _STOPPED_WITHOUT_SENTINEL_REASON
        assert payload["crashed"] is False
        # lane is load-bearing: `cw event tail --lane` filters on it.
        assert payload["lane"] == "lane-b"

    @pytest.mark.parametrize(
        ("status", "disposition", "task_session_id"),
        [
            (QueueItemStatus.BLOCKED_ON_USER, "gh_check_blocked", "sess-2135"),
            (QueueItemStatus.RUNNING, None, "sess-other"),
            (QueueItemStatus.COMPLETED, None, "sess-2135"),
        ],
        ids=["already-parked", "no-matching-task", "terminal"],
    )
    def test_non_running_or_unmatched_rows_are_untouched(
        self,
        tmp_config_dir: Path,
        status: QueueItemStatus,
        disposition: str | None,
        task_session_id: str,
    ) -> None:
        """Only a RUNNING row this session owns transitions; everything else no-ops."""
        self._park(
            status=status, disposition=disposition, task_session_id=task_session_id
        )

        task = next(t for t in load_dev_queue().tasks if t.ticket_id == self.TICKET)
        assert task.status == status
        assert task.disposition == disposition
        assert (
            self._events_of(OrchestratorEventType.TASK_TRANSITION, "t-2135-noop-tr")
            == []
        )
        assert (
            self._events_of(
                OrchestratorEventType.SESSION_NEEDS_ATTENTION, "t-2135-noop-att"
            )
            == []
        )

    def test_disposition_is_not_reap_eligible(self) -> None:
        """Concierge's false-park requeue must never auto-retry this park."""
        assert _STOPPED_WITHOUT_SENTINEL_REASON not in _REAP_ELIGIBLE_DISPOSITIONS_BASE


def _blocked_autodev_payload(
    ticket_id: str,
    *,
    stage_reached: str = "stage2_impl",
    scope: dict[str, Any] | None = None,
    blocker: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Minimal valid AutoDevResult with status='blocked'.

    Routes through STAGE_FAILURE (Rule 5) → BLOCKED_ON_USER when applied.
    Defaults reproduce the original post-impl (stage2_impl) shape; pass
    ``stage_reached``/``scope``/``blocker`` to reshape for other stages -- e.g.
    #1676's pre-impl (stage1_plan) earlier-stage-blocked coverage, which needs
    ``scope.lines_actual=None`` to satisfy the pre-impl-exit invariant.
    """
    return {
        "schema_version": 4,
        "ticket_id": ticket_id,
        "status": "blocked",
        "stage_reached": stage_reached,
        "scope": scope
        or {
            "tier": "small",
            "files": 1,
            "lines_estimate": 10,
            "lines_actual": 5,
            "forbidden_touched": False,
        },
        "plan_source": "github_issue_existing",
        "branch": None,
        "worktree_path": None,
        "fork_point_sha": None,
        "commits": [],
        "pr": None,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "HIGH",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "EXIT_FOR_HUMAN_REVIEW",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": blocker
        or {
            "stage": "stage2_impl",
            "reason": "agent_block",
            "details": "still failing",
        },
        "next_actions": [],
    }


class TestFindRunningTaskForSession:
    """The Stop hook's cheap precondition lookup, fail-closed (#2135).

    A corrupt ``dev_queue.json`` must read as "no row, defer", never as an
    exception out of the Stop hook: ``load_dev_queue`` raises for a torn file,
    a schema-invalid payload and a non-object top level alike.
    """

    TICKET = "T-2135-lookup"
    SESSION = "sess-lookup"

    def _seed(self, **overrides: object) -> None:
        kwargs: dict[str, object] = {
            "ticket_id": self.TICKET,
            "client": "test-client",
            "status": QueueItemStatus.RUNNING,
            "session_id": self.SESSION,
        }
        kwargs.update(overrides)
        save_dev_queue(DevQueueStore(tasks=[_make_ticket_task(**kwargs)]))

    def test_returns_the_running_row_this_session_owns(
        self, tmp_config_dir: Path
    ) -> None:
        from cw.reconcile import find_running_task_for_session

        self._seed()

        task = find_running_task_for_session(self.TICKET, self.SESSION)

        assert task is not None
        assert task.ticket_id == self.TICKET

    def test_a_non_running_row_is_none(self, tmp_config_dir: Path) -> None:
        from cw.reconcile import find_running_task_for_session

        self._seed(status=QueueItemStatus.BLOCKED_ON_USER)

        assert find_running_task_for_session(self.TICKET, self.SESSION) is None

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param("{ not json", id="invalid-json"),
            pytest.param('{"schema_version": 1, "tasks": "nope"}', id="schema-invalid"),
            pytest.param("[]", id="top-level-list"),
        ],
    )
    def test_a_corrupt_queue_is_none_with_one_warning(
        self,
        tmp_config_dir: Path,
        caplog: pytest.LogCaptureFixture,
        payload: str,
    ) -> None:
        from cw.config import dev_queue_file
        from cw.reconcile import find_running_task_for_session

        self._seed()
        queue_path = dev_queue_file()
        queue_path.write_text(payload, encoding="utf-8")
        before = queue_path.read_bytes()

        with caplog.at_level(logging.WARNING, logger="cw.reconcile._shared"):
            assert find_running_task_for_session(self.TICKET, self.SESSION) is None

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert "find_running_task_for_session" in message
        assert self.TICKET in message
        assert warnings[0].exc_info is None
        assert queue_path.read_bytes() == before


class TestRouteStoppedWithoutSentinelCorruptQueue:
    """The park's authoritative reload is fail-closed too (#2135).

    ``_route_stopped_without_sentinel`` re-reads the queue under
    ``dev_queue_lock`` before mutating. A corrupt payload there must abort the
    park silently rather than raise out of ``cw signal-stop``.
    """

    TICKET = "T-2135-reload"

    def test_a_corrupt_queue_at_reload_parks_nothing(
        self, tmp_config_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        from cw.config import dev_queue_file

        session = _make_daemon_session(
            id="sess-reload",
            name=f"test-client/auto-dev/{self.TICKET}",
            client="test-client",
            lane="lane-b",
            claude_session_id="claude-uuid-reload",
        )
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _make_ticket_task(
                        ticket_id=self.TICKET,
                        client="test-client",
                        status=QueueItemStatus.RUNNING,
                        session_id=session.id,
                        stage=Stage.PLAN,
                    )
                ]
            )
        )
        queue_path = dev_queue_file()
        queue_path.write_text("{ not json", encoding="utf-8")
        before = queue_path.read_bytes()
        events_before = len(read_events())

        with caplog.at_level(logging.WARNING, logger="cw.reconcile._shared"):
            _route_stopped_without_sentinel(self.TICKET, session)

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "_route_stopped_without_sentinel" in warnings[0].getMessage()
        assert queue_path.read_bytes() == before
        assert len(read_events()) == events_before


class TestApplySentinelToTaskLateRescue:
    """GitHub #918: a late Stop-hook sentinel must rescue an idle-parked task.

    The idle watchdog can park a still-completing session BLOCKED_ON_USER
    (retaining session_id). When the late sentinel arrives, the widened
    _apply_sentinel_to_task lookup re-finds the parked task and routes it
    through the shared _route_staged_decision. Returns True iff a parked task
    was rescued via the AutoDevResult arm.
    """

    def _seed_parked_task(
        self,
        tmp_config_dir: Path,
        *,
        ticket_id: str,
        session_id: str,
        stage: Stage,
        scope_hint: str = "small",
        status: QueueItemStatus = QueueItemStatus.BLOCKED_ON_USER,
    ) -> None:
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        task = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=status,
            session_id=session_id,  # retained across the park (#918)
            stage=stage,
            scope_hint=scope_hint,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

    def test_late_stage_complete_rescues_parked_task_nonterminal(
        self, tmp_config_dir: Path
    ) -> None:
        """Parked at IMPL + late stage_complete → PENDING at REVIEW; return True."""
        ticket_id, session_id = "GH-918-nonterm", "sess-918-nonterm"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        self._seed_parked_task(
            tmp_config_dir,
            ticket_id=ticket_id,
            session_id=session_id,
            stage=Stage.IMPL,
        )
        sentinel = AutoDevResult.model_validate(_stage_complete_payload())

        rescued = _apply_sentinel_to_task(ticket_id, session, sentinel).rescued

        assert rescued is True
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.REVIEW

    def test_late_shipped_rescues_parked_task_terminal_preserves_pr_url(
        self, tmp_config_dir: Path
    ) -> None:
        """Parked at FINALIZE + late shipped → COMPLETED + pr_url; return True."""
        ticket_id, session_id = "GH-918-ship", "sess-918-ship"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        self._seed_parked_task(
            tmp_config_dir,
            ticket_id=ticket_id,
            session_id=session_id,
            stage=Stage.FINALIZE,
        )
        sentinel = AutoDevResult.model_validate(_shipped_salvage_payload())

        rescued = _apply_sentinel_to_task(ticket_id, session, sentinel).rescued

        assert rescued is True
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.COMPLETED
        assert t.disposition == "shipped"
        assert t.pr_url == "https://github.com/foo/bar/pull/99"

    def test_late_no_op_rescues_parked_task(self, tmp_config_dir: Path) -> None:
        """Parked + late no_op → COMPLETED disposition='no_op'; return True."""
        ticket_id, session_id = "GH-918-noop", "sess-918-noop"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        self._seed_parked_task(
            tmp_config_dir,
            ticket_id=ticket_id,
            session_id=session_id,
            stage=Stage.PLAN,
        )
        sentinel = AutoDevResult.model_validate(_no_op_salvage_payload())

        rescued = _apply_sentinel_to_task(ticket_id, session, sentinel).rescued

        assert rescued is True
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.COMPLETED
        assert t.disposition == "no_op"

    def test_late_blocked_autodevresult_reparks_parked_task(
        self, tmp_config_dir: Path
    ) -> None:
        """Parked + late AutoDevResult(blocked) → stays BLOCKED_ON_USER; return True.

        The #923 disposition re-stamp is allowed (Comment 2 rule 5) — rescue
        reports True because the AutoDevResult arm handled a parked task.
        """
        ticket_id, session_id = "GH-918-blk", "sess-918-blk"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        self._seed_parked_task(
            tmp_config_dir,
            ticket_id=ticket_id,
            session_id=session_id,
            stage=Stage.IMPL,
        )
        sentinel = AutoDevResult.model_validate(_blocked_autodev_payload(ticket_id))

        rescued = _apply_sentinel_to_task(ticket_id, session, sentinel).rescued

        assert rescued is True
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.disposition == "blocked"

    def test_late_blocked_result_leaves_parked_task_untouched(
        self, tmp_config_dir: Path
    ) -> None:
        """Parked + late BlockedResult → task untouched; return False (Comment 9).

        A malformed/unknown-status sentinel carries no success signal, so the
        parked task must not be mutated (no false FAILED, no false completion).
        """
        ticket_id, session_id = "GH-918-blkres", "sess-918-blkres"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        self._seed_parked_task(
            tmp_config_dir,
            ticket_id=ticket_id,
            session_id=session_id,
            stage=Stage.IMPL,
        )
        sentinel = parse_stdout(
            "<<<AUTO_DEV_RESULT\n"
            f'{{"schema_version": 4, "ticket_id": "{ticket_id}", '
            '"status": "proceed"}\n'
            "AUTO_DEV_RESULT>>>"
        )
        assert isinstance(sentinel, BlockedResult)
        assert sentinel.blocker.reason == "status_unknown"

        rescued = _apply_sentinel_to_task(ticket_id, session, sentinel).rescued

        assert rescued is False
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.disposition is None

    def test_running_task_autodevresult_returns_false(
        self, tmp_config_dir: Path
    ) -> None:
        """RUNNING task + stage_complete advances (existing #698) and returns False.

        Only a parked (BLOCKED_ON_USER) rescue reports True; the live RUNNING
        path returns False even though it advances.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-918-run", "sess-918-run"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        task = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.IMPL,
            scope_hint="small",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        sentinel = AutoDevResult.model_validate(_stage_complete_payload())

        rescued = _apply_sentinel_to_task(ticket_id, session, sentinel).rescued

        assert rescued is False
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.REVIEW

    def test_running_blocked_result_unchanged(self, tmp_config_dir: Path) -> None:
        """RUNNING task + validation_failed BlockedResult still routes as today.

        Regression guard on the widened lookup: the BlockedResult arms must run
        only for RUNNING and behave exactly as before (PENDING + clear session).
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-918-runblk", "sess-918-runblk"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        task = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.IMPL,
            attempts=1,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        sentinel = parse_stdout(
            "<<<AUTO_DEV_RESULT\n"
            "{\n"
            '  "schema_version": 4,\n'
            f'  "ticket_id": "{ticket_id}",\n'
            '  "status": "shipped",\n'
            '  "stage_reached": "stage5_post_create",\n'
            '  "scope": {"tier": "small", "files": 1, "lines_estimate": 10, '
            '"lines_actual": 5, "forbidden_touched": false},\n'
            '  "plan_source": "github_issue_existing",\n'
            '  "branch": "auto-dev/918",\n'
            '  "worktree_path": null,\n'
            '  "fork_point_sha": "abc123",\n'
            '  "commits": ["def456"],\n'
            '  "pr": null,\n'
            '  "review": {"must_fix_initial": 0, "should_fix": 0, '
            '"fix_cycles_used": 0},\n'
            '  "health": {"lowest_agent_confidence": "HIGH", '
            '"any_incomplete_risk": false, "shortcuts": [], '
            '"recommendation": "PROCEED", "downgrade_applied": false, '
            '"fix_loop_escalated": false},\n'
            '  "friction_highlights": [],\n'
            '  "blocker": null,\n'
            '  "next_actions": ["wait_for_ci"]\n'
            "}\n"
            "AUTO_DEV_RESULT>>>"
        )
        assert isinstance(sentinel, BlockedResult)
        assert sentinel.blocker.reason == "validation_failed"

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome.rescued is False
        assert outcome.routed is True
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None

    def test_running_no_result_emitted_requeues(self, tmp_config_dir: Path) -> None:
        """RUNNING task + transient no_result_emitted → PENDING, session cleared.

        Regression guard on the extracted _route_blocked_result_to_task helper:
        the transient parse-failure branch must still re-queue a RUNNING task.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-918-transient", "sess-918-transient"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        task = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.IMPL,
            attempts=1,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        sentinel = parse_stdout("narrative only, no sentinel block emitted\n")
        assert isinstance(sentinel, BlockedResult)
        assert sentinel.blocker.reason == "no_result_emitted"

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome.rescued is False
        assert outcome.routed is True
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None

    def test_late_sentinel_rescues_signoff_parked_task(
        self, tmp_config_dir: Path
    ) -> None:
        """A signoff-parked (AWAITING_OPERATOR_SIGNOFF) task is rescued by a late
        sentinel the same way a BLOCKED_ON_USER task is (#990).

        No signoff is configured on the ``staged_client`` written here, so
        this exercises only the widened membership lookup (touch-point #30)
        -- not the signoff gate re-firing.
        """
        ticket_id, session_id = "GH-990-signoff", "sess-990-signoff"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        self._seed_parked_task(
            tmp_config_dir,
            ticket_id=ticket_id,
            session_id=session_id,
            stage=Stage.IMPL,
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        sentinel = AutoDevResult.model_validate(_stage_complete_payload())

        rescued = _apply_sentinel_to_task(ticket_id, session, sentinel).rescued

        assert rescued is True
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.REVIEW

    def test_late_sentinel_re_parks_signoff_ticket_at_review_idempotently(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The realistic signoff-rescue case: a task parked AWAITING_OPERATOR_
        SIGNOFF at Stage.REVIEW (the only stage the gate ever fires at) with
        signoff still configured, re-entering via a late duplicate sentinel.

        Unlike ``test_late_sentinel_rescues_signoff_parked_task`` (which seeds
        an IMPL-stage state unreachable through any real gate-firing path, to
        isolate the widened membership lookup), this seeds the actual
        production state: the gate re-fires on re-entry through
        ``_route_staged_decision`` and re-parks the ticket at
        AWAITING_OPERATOR_SIGNOFF -- a true no-op, not an accidental advance
        to FINALIZE (#990).
        """
        ticket_id, session_id = "GH-990-signoff-review", "sess-990-signoff-review"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        self._seed_parked_task(
            tmp_config_dir,
            ticket_id=ticket_id,
            session_id=session_id,
            stage=Stage.REVIEW,
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        store = load_dev_queue()
        store.tasks[0].signoff = "operator"
        save_dev_queue(store)
        # stage_reached must match the seeded Stage.REVIEW task -- the shared
        # _stage_complete_payload() fixture carries stage_reached=stage2_impl
        # (IMPL), which would now be a stage-mismatch refusal under #1019's
        # guard rather than exercising the #918 rescue arm's signoff re-park.
        payload = _stage_complete_payload()
        payload["stage_reached"] = "stage3_review"
        # #1870: the shared fixture's review block defaults agents_run to 0,
        # which is now itself a review-health gate condition at REVIEW -- and
        # that gate outranks signoff, so leaving it would park the row
        # BLOCKED_ON_USER/review_health_gate and stop exercising the signoff
        # re-park this test exists for. A real REVIEW-stage stage_complete
        # reports the reviewers that ran.
        payload["review"] = {**payload["review"], "agents_run": 2}
        # #2123: exactly the same shape of fixture correction as #1870's above,
        # one gate further up. The review-staleness gate outranks signoff too,
        # and a review block with no reviewed_sha is one of its park
        # conditions -- so without a sha matching the measured HEAD this row
        # would park BLOCKED_ON_USER/review_artifacts_stale and stop exercising
        # the signoff re-park. A real REVIEW-stage stage_complete reports the
        # sha its reviewers ran against; the task carries no real worktree
        # here, so the measurement is stubbed to agree with it.
        payload["review"] = {**payload["review"], "reviewed_sha": "signoff-head"}
        # The gate fails closed on an unresolvable worktree before it reaches
        # the probe, so the resolution is stubbed alongside the measurement.
        monkeypatch.setattr(
            "cw.dispatch.review_gates.resolve_task_worktree",
            lambda _t, _c: Path("/stub-worktree"),
        )
        monkeypatch.setattr(
            "cw.dispatch.review_gates.current_head_sha", lambda _p: "signoff-head"
        )
        sentinel = AutoDevResult.model_validate(payload)

        rescued = _apply_sentinel_to_task(ticket_id, session, sentinel).rescued

        assert rescued is True
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert t.stage == Stage.REVIEW
        assert t.disposition == "signoff_gate"

    def test_late_sentinel_stage_mismatch_refuses_rescue_reports_not_rescued(
        self, tmp_config_dir: Path
    ) -> None:
        """A stale sentinel against a parked task refuses the #918 rescue (#1019).

        Parked at REVIEW; the late sentinel carries stage_reached=stage2_impl
        (a previous IMPL leg). The shared stage-mismatch guard refuses to route
        it -- the task must stay untouched at REVIEW, and rescued must report
        False (no rescue actually happened), not True.
        """
        ticket_id, session_id = "GH-1019-mismatch-parked", "sess-1019-mismatch-parked"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        self._seed_parked_task(
            tmp_config_dir,
            ticket_id=ticket_id,
            session_id=session_id,
            stage=Stage.REVIEW,
        )
        sentinel = AutoDevResult.model_validate(_stage_complete_payload())

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome.rescued is False
        assert outcome.routed is False
        assert outcome.stage_refused is True
        assert outcome.refused_stage == Stage.REVIEW
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.stage == Stage.REVIEW
        assert t.disposition is None

    def test_running_task_stage_mismatch_returns_not_routed(
        self, tmp_config_dir: Path
    ) -> None:
        """RUNNING + mismatched sentinel → SentinelRouteOutcome(False, False) (#1019).

        The task stays RUNNING (no status transition, no disposition stamp) --
        a true no-op on the mismatch path, mirroring the parked-task refusal.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-1019-mismatch-running", "sess-1019-mismatch-running"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        task = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.REVIEW,
            scope_hint="small",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        sentinel = AutoDevResult.model_validate(_stage_complete_payload())

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome.rescued is False
        assert outcome.routed is False
        assert outcome.stage_refused is True
        assert outcome.refused_stage == Stage.REVIEW
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.RUNNING
        assert t.stage == Stage.REVIEW
        assert t.disposition is None

    def test_apply_sentinel_to_task_target_none_returns_routed_true(
        self, tmp_config_dir: Path
    ) -> None:
        """No matching task found → SentinelRouteOutcome(rescued=False, routed=True).

        Regression guard: a lookup miss has nothing to refuse, so `routed` must
        stay True -- callers that gate session completion on `routed` (the
        phantom sweep, #1019) must still complete the session in this case,
        matching pre-#1019 behavior for an unmatched ticket_id/session_id pair.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        sentinel = AutoDevResult.model_validate(_stage_complete_payload())

        outcome = _apply_sentinel_to_task(
            "GH-1019-no-target",
            _make_daemon_session(id="sess-no-target", worktree_path=None),
            sentinel,
        )

        assert outcome == SentinelRouteOutcome(
            rescued=False, routed=True, landed_terminal=False
        )


class TestApplySentinelToTaskRoutedFalseFailedRace:
    """GitHub #1189: `routed` must reflect a FAILED-landing BlockedResult write,
    and a lookup miss must distinguish "raced to terminal" from "no such task".

    Pre-#1189, ``_route_blocked_result_to_task`` returned ``None`` and its sole
    call site discarded the value, so ``routed`` stayed at its default ``True``
    even when the call just landed the task terminal-FAILED. Separately, the
    lookup-miss branch conflated "no matching task at all" with "a matching
    task exists but is outside OCCUPIED_LANE_STATUSES" (raced to terminal by a
    concurrent caller) -- both returned ``routed=True``. Both must now report
    ``routed=False`` so callers do not complete/rescue a session whose task
    independently landed FAILED.
    """

    def test_running_task_blocked_result_deterministic_failure_returns_routed_false(
        self, tmp_config_dir: Path
    ) -> None:
        """RUNNING + deterministic parse-failure BlockedResult at the attempt
        cap → routed=False (#2401).

        Pre-#2401 this landed FAILED unconditionally on the first occurrence
        (attempts=1), bypassing any evidence-based cap. It now shares
        ``_VALIDATION_FAILED_MAX_ATTEMPTS`` with the validation_failed branch
        (see the below-cap sibling test), landing FAILED only at the cap.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-1189-schema", "sess-1189-schema"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        task = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.IMPL,
            attempts=_VALIDATION_FAILED_MAX_ATTEMPTS,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        sentinel = BlockedResult(
            blocker=Blocker(
                stage="unknown",
                reason=BLOCKER_REASON_SCHEMA_VERSION_UNSUPPORTED,
                details="test: unsupported schema_version",
            )
        )

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome.routed is False
        assert outcome.rescued is False
        assert outcome.landed_terminal is True
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.FAILED
        assert t.disposition == "abandoned"
        # GitHub #2401: every FAILED/abandoned landing in
        # _route_blocked_result_to_task now persists the rejected sentinel,
        # closing the #1266 gap for this branch too.
        assert t.last_blocked_result == sentinel.model_dump(mode="json")

    def test_running_task_blocked_result_deterministic_under_cap_requeues_pending(
        self, tmp_config_dir: Path
    ) -> None:
        """RUNNING + deterministic parse-failure BlockedResult below the
        attempt cap → PENDING, session cleared, requeue event emitted (#2401).

        GitHub #2077 incident: a live worker's schema_version_unsupported
        BlockedResult landed its task terminal FAILED on the first
        occurrence while the worker was still working. This is evidence-based
        (repeated identical rejection), not a clock -- no transcript-age
        check, unlike the catch-all's #1406 liveness veto (ADR-0014 Plan
        Soundness resolution R1/R3).
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-2401-schema-under-cap", "sess-2401-schema"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        task = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.IMPL,
            attempts=1,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        sentinel = BlockedResult(
            blocker=Blocker(
                stage="unknown",
                reason=BLOCKER_REASON_SCHEMA_VERSION_UNSUPPORTED,
                details="test: unsupported schema_version",
            )
        )

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome.routed is True
        assert outcome.landed_terminal is False
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None
        assert t.last_blocked_result is None
        requeued = [
            e
            for e in read_events()
            if e.type == OrchestratorEventType.SENTINEL_BLOCKED_RESULT_REQUEUED
        ]
        assert len(requeued) == 1
        assert requeued[0].payload["ticket_id"] == ticket_id
        assert requeued[0].payload["client"] == "staged-client"
        assert requeued[0].payload["session_id"] == session_id
        assert requeued[0].payload["blocker_reason"] == (
            BLOCKER_REASON_SCHEMA_VERSION_UNSUPPORTED
        )
        assert requeued[0].payload["attempts"] == 1
        assert requeued[0].payload["attempt_cap"] == _VALIDATION_FAILED_MAX_ATTEMPTS

    def test_running_task_blocked_result_deterministic_requeue_disabled_lands_failed(
        self, tmp_config_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Deterministic-parse requeue gated off (#2401 rollout) → FAILED on
        first occurrence, bypassing the attempt cap entirely.

        No clients.yaml is written, so ``get_client`` raises ``CwError`` (the
        "legacy/local queue row has no usable clients.yaml entry" case the
        ``_blocked_result_requeue_enabled`` docstring calls out) and the
        client fails closed to ``blocked_result_requeue_enabled=False``. The
        shadow-mode warning fires and the FAILED landing persists the
        rejected sentinel, same as the pre-#2401 unconditional-FAILED
        behavior -- attempts=1 is already below ``_VALIDATION_FAILED_MAX_
        ATTEMPTS``, proving the cap plays no part while disabled.
        """
        ticket_id, session_id = "GH-2401-schema-disabled", "sess-2401-disabled"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        task = TicketTask(
            ticket_id=ticket_id,
            client="unconfigured-client",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.IMPL,
            attempts=1,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        sentinel = BlockedResult(
            blocker=Blocker(
                stage="unknown",
                reason=BLOCKER_REASON_SCHEMA_VERSION_UNSUPPORTED,
                details="test: unsupported schema_version, rollout disabled",
            )
        )

        with caplog.at_level(logging.WARNING, logger="cw.reconcile._shared"):
            outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome.routed is False
        assert outcome.rescued is False
        assert outcome.landed_terminal is True
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.FAILED
        assert t.disposition == "abandoned"
        assert t.last_blocked_result == sentinel.model_dump(mode="json")
        assert any(
            "sentinel.blocked_result_requeue_shadowed" in r.message
            for r in caplog.records
        )

    def test_running_task_blocked_result_catch_all_requeues_when_rollout_disabled(
        self, tmp_config_dir: Path
    ) -> None:
        """#2405: the catch-all uses the attempt cap even for disabled clients."""
        ticket_id, session_id = "GH-2405-catchall-disabled", "sess-2405-disabled"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        task = TicketTask(
            ticket_id=ticket_id,
            client="unconfigured-client",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.IMPL,
            attempts=1,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        sentinel = BlockedResult(
            blocker=Blocker(
                stage="unknown",
                reason="unknown_reason_xyz",
                details="test: catch-all with rollout disabled",
            )
        )

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome.routed is True
        assert outcome.landed_terminal is False
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None
        assert t.last_blocked_result is None
        assert [
            e
            for e in read_events()
            if e.type == OrchestratorEventType.SENTINEL_BLOCKED_RESULT_REQUEUED
        ]

    def test_running_task_blocked_result_validation_failed_at_cap_returns_routed_false(
        self, tmp_config_dir: Path
    ) -> None:
        """RUNNING + validation_failed at the attempt cap → routed=False, FAILED."""
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-1189-vfcap", "sess-1189-vfcap"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        task = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.IMPL,
            attempts=_VALIDATION_FAILED_MAX_ATTEMPTS,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        sentinel = BlockedResult(
            blocker=Blocker(
                stage="unknown",
                reason=BLOCKER_REASON_VALIDATION_FAILED,
                details="test: validation failed at cap",
            )
        )

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome.routed is False
        assert outcome.landed_terminal is True
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.FAILED
        assert t.disposition == "abandoned"
        # GitHub #2401: every FAILED/abandoned landing in
        # _route_blocked_result_to_task now persists the rejected sentinel --
        # this validation_failed-at-cap branch is no longer untouched.
        assert t.last_blocked_result == sentinel.model_dump(mode="json")

    def test_running_task_blocked_result_validation_failed_under_cap_emits_event(
        self, tmp_config_dir: Path
    ) -> None:
        """RUNNING + validation_failed below the attempt cap → PENDING,
        session cleared, requeue event emitted (#2401).

        Pre-#2401 this branch re-queued silently (no durable trace). The new
        shared ``_requeue_blocked_result_under_cap`` helper now emits
        ``SENTINEL_BLOCKED_RESULT_REQUEUED`` here too, previously only
        exercised by the deterministic-parse branch's own sibling test.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-2401-vf-under-cap", "sess-2401-vf-under-cap"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        task = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.IMPL,
            attempts=1,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        sentinel = BlockedResult(
            blocker=Blocker(
                stage="unknown",
                reason=BLOCKER_REASON_VALIDATION_FAILED,
                details="test: validation failed under cap",
            )
        )

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome.routed is True
        assert outcome.landed_terminal is False
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None
        assert t.last_blocked_result is None
        requeued = [
            e
            for e in read_events()
            if e.type == OrchestratorEventType.SENTINEL_BLOCKED_RESULT_REQUEUED
        ]
        assert len(requeued) == 1
        assert requeued[0].payload["ticket_id"] == ticket_id
        assert requeued[0].payload["client"] == "staged-client"
        assert requeued[0].payload["session_id"] == session_id
        assert requeued[0].payload["blocker_reason"] == BLOCKER_REASON_VALIDATION_FAILED
        assert requeued[0].payload["attempts"] == 1
        assert requeued[0].payload["attempt_cap"] == _VALIDATION_FAILED_MAX_ATTEMPTS

    def test_running_task_blocked_result_unknown_reason_returns_routed_false(
        self, tmp_config_dir: Path
    ) -> None:
        """RUNNING + unrecognised blocker reason at the cap → routed=False, FAILED.

        Companion/superset of ``test_signal_stop_unknown_blocker_reason_marks_
        failed`` (tests/test_cli.py), which pins the same call through the real
        CLI-adjacent path and now also asserts ``outcome.routed is False``.
        #2405: the catch-all shares the attempt cap, so the FAILED landing is
        pinned at ``_VALIDATION_FAILED_MAX_ATTEMPTS``.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-1189-unknown", "sess-1189-unknown"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        task = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.IMPL,
            attempts=_VALIDATION_FAILED_MAX_ATTEMPTS,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        sentinel = BlockedResult(
            blocker=Blocker(
                stage="unknown",
                reason="unknown_reason_xyz",
                details="test: unrecognised reason code",
            )
        )

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome.routed is False
        assert outcome.landed_terminal is True
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.FAILED
        assert t.disposition == "abandoned"
        # GitHub #1266: the unrecognized-reason catch-all now persists the
        # rejected sentinel.
        assert t.last_blocked_result == sentinel.model_dump(mode="json")

    def test_route_blocked_result_catch_all_writes_last_blocked_result(
        self, tmp_config_dir: Path
    ) -> None:
        """GitHub #1266: the unrecognized-reason catch-all persists the
        rejected sentinel.

        Calls _route_blocked_result_to_task directly with an
        unrecognized-reason BlockedResult. Confirms the existing FAILED/
        abandoned landing is unchanged AND the new diagnostic write lands
        so an operator can distinguish "no sentinel yet"
        (last_blocked_result=None) from "a rejected sentinel landed this
        FAILED."

        #2405: the catch-all shares the attempt cap, so the FAILED landing is
        pinned at ``_VALIDATION_FAILED_MAX_ATTEMPTS``.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        target = TicketTask(
            ticket_id="GH-1266-catchall",
            client="staged-client",
            status=QueueItemStatus.RUNNING,
            session_id="sess-1266-catchall",
            stage=Stage.IMPL,
            attempts=_VALIDATION_FAILED_MAX_ATTEMPTS,
        )
        sentinel = BlockedResult(
            blocker=Blocker(
                stage="unknown",
                reason="status_unknown",
                details="test: unresolved placeholder sentinel",
            )
        )

        session = _make_daemon_session(id="sess-1266-catchall", worktree_path=None)

        routed = _route_blocked_result_to_task(target, session, sentinel)

        assert routed is False
        assert target.status == QueueItemStatus.FAILED
        assert target.disposition == "abandoned"
        assert target.last_blocked_result == sentinel.model_dump(mode="json")
        assert [
            e
            for e in read_events()
            if e.type == OrchestratorEventType.SESSION_SENTINEL_LIVENESS_VETOED
        ] == []

    def test_apply_sentinel_to_task_race_already_failed_task_returns_routed_false(
        self, tmp_config_dir: Path
    ) -> None:
        """A same-ticket/session task already raced to FAILED → routed=False.

        Simulates a concurrent winner's ``_route_blocked_result_to_task`` write
        landing FAILED just before this caller's own lookup runs. The task row
        must be left byte-for-byte unchanged -- this call has nothing to route.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-1189-race", "sess-1189-race"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        completed_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        task = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.FAILED,
            session_id=session_id,
            stage=Stage.IMPL,
            disposition="abandoned",
            completed_at=completed_at,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        # An arbitrary valid sentinel -- must never reach the dispatch branch,
        # since the lookup misses (task is outside OCCUPIED_LANE_STATUSES).
        sentinel = AutoDevResult.model_validate(_stage_complete_payload())

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome == SentinelRouteOutcome(
            rescued=False,
            routed=False,
            landed_terminal=False,
            task_already_terminal=True,
        )
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == QueueItemStatus.FAILED
        assert t.disposition == "abandoned"
        assert t.completed_at == completed_at

    def test_apply_sentinel_to_task_race_pending_task_not_already_terminal(
        self, tmp_config_dir: Path
    ) -> None:
        """A same-ticket/session task raced to PENDING → task_already_terminal=False.

        PENDING is outside ``OCCUPIED_LANE_STATUSES`` but is redispatch-
        eligible, not terminal (#1692) -- unlike the FAILED/COMPLETED/
        CANCELLED case above, this must NOT be classified as safe-to-complete.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-1692-race-pending", "sess-1692-race-pending"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        task = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.PENDING,
            session_id=session_id,
            stage=Stage.IMPL,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        sentinel = AutoDevResult.model_validate(_stage_complete_payload())

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome == SentinelRouteOutcome(
            rescued=False,
            routed=False,
            landed_terminal=False,
            task_already_terminal=False,
        )
        # Round-2 (#1692): a non-terminal excluded row (PENDING) is
        # redispatch-eligible, not a race -- it must emit no race-miss event.
        events = [
            e
            for e in read_events()
            if e.type == OrchestratorEventType.SENTINEL_RACE_MISS
        ]
        assert events == []

    def test_apply_sentinel_to_task_race_miss_logs_warning(
        self, tmp_config_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A race-miss (matched-but-excluded lookup) logs a WARNING.

        Companion to ``test_apply_sentinel_to_task_race_already_failed_task_
        returns_routed_false``: this pins the operator-visibility signal
        added alongside that fix -- before it, this branch resolved with no
        signal at all distinguishing it from "no such task ever existed."
        """
        import logging

        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-1189-race-log", "sess-1189-race-log"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        task = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.FAILED,
            session_id=session_id,
            stage=Stage.IMPL,
            disposition="abandoned",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        sentinel = AutoDevResult.model_validate(_stage_complete_payload())

        with caplog.at_level(logging.WARNING):
            outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome.routed is False
        assert any(
            "sentinel_race_miss_detected" in rec.message for rec in caplog.records
        )
        assert any(ticket_id in rec.message for rec in caplog.records)

        events = [
            e
            for e in read_events()
            if e.type == OrchestratorEventType.SENTINEL_RACE_MISS
        ]
        assert len(events) == 1
        assert events[0].payload["ticket_id"] == ticket_id
        assert events[0].payload["session_id"] == session_id
        # Round-2 (#1692): client field added, matching the sibling
        # SESSION_SENTINEL_LIVENESS_VETOED payload.
        assert events[0].payload["client"] == "staged-client"

    def test_apply_sentinel_to_task_unrelated_task_present_still_returns_routed_true(
        self, tmp_config_dir: Path
    ) -> None:
        """A non-empty store with no matching row still reports routed=True.

        Companion to ``test_apply_sentinel_to_task_target_none_returns_routed_
        true`` (which pins the fully-empty-store case): this pins the
        non-empty-store, no-match variant, proving the loop doesn't
        false-positive the race flag on an unrelated row.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        other_task = TicketTask(
            ticket_id="GH-1189-other",
            client="staged-client",
            status=QueueItemStatus.RUNNING,
            session_id="sess-1189-other",
            stage=Stage.IMPL,
        )
        save_dev_queue(DevQueueStore(tasks=[other_task]))
        sentinel = AutoDevResult.model_validate(_stage_complete_payload())

        outcome = _apply_sentinel_to_task(
            "GH-1189-no-match",
            _make_daemon_session(id="sess-1189-no-match", worktree_path=None),
            sentinel,
        )

        assert outcome == SentinelRouteOutcome(
            rescued=False, routed=True, landed_terminal=False
        )

    def test_lookup_excluded_row_before_occupied_row_still_routes(
        self, tmp_config_dir: Path
    ) -> None:
        """An excluded-status row preceding the occupied match must not short-
        circuit the loop to a false race-miss (post-review amendment A2).

        Seeds TWO tasks sharing the same ticket_id+session_id shape -- an
        excluded-status (FAILED) row ordered before the occupied (RUNNING)
        row -- and asserts the loop keeps scanning and routes to the occupied
        match rather than reporting routed=False on the first (excluded) hit.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-1189-order", "sess-1189-order"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        excluded_row = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.FAILED,
            session_id=session_id,
            stage=Stage.IMPL,
            disposition="abandoned",
        )
        occupied_row = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.IMPL,
        )
        save_dev_queue(DevQueueStore(tasks=[excluded_row, occupied_row]))
        sentinel = AutoDevResult.model_validate(_stage_complete_payload())

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome.routed is True
        t = next(
            t
            for t in load_dev_queue().tasks
            if t.ticket_id == ticket_id and t.status != QueueItemStatus.FAILED
        )
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.REVIEW

    def test_lookup_terminal_row_with_cleared_session_id_falls_to_true_miss(
        self, tmp_config_dir: Path
    ) -> None:
        """A terminal row whose session_id was cleared must not match the
        excluded-status branch (post-review amendment A3, soundness pin).

        The R3 lookup split's safety rests on an assumed precondition: every
        write that lands a task terminal with a cleared session_id
        (``cancel_ticket``/``cancel_task_for_session``/the PENDING branches of
        ``_route_blocked_result_to_task``) clears ``session_id`` in the SAME
        write as the status transition, so a terminal row should never carry a
        session_id that still matches an in-flight caller's lookup. This test
        exercises that assumed precondition directly (not a system-wide
        guarantee across every write site): given a CANCELLED task with
        session_id=None, the lookup must fall through to the truly-absent
        (routed=True) case, not the excluded-status-match (routed=False) case.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-1189-cleared", "sess-1189-cleared"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        stale_row = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.CANCELLED,
            session_id=None,
            stage=Stage.IMPL,
            disposition="cancelled",
        )
        save_dev_queue(DevQueueStore(tasks=[stale_row]))
        sentinel = AutoDevResult.model_validate(_stage_complete_payload())

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome == SentinelRouteOutcome(
            rescued=False, routed=True, landed_terminal=False
        )

    @pytest.mark.parametrize("terminal_first", [True, False])
    def test_duplicate_excluded_rows_mixed_terminal_never_already_terminal(
        self, tmp_config_dir: Path, terminal_first: bool
    ) -> None:
        """Round-3 (#1692): a terminal + non-terminal excluded duplicate row
        must classify as NOT already-terminal, regardless of scan order.

        Before the round-3 fix, ``excluded_status``/``excluded_client`` were
        overwritten on every excluded match (last-seen-wins), so whichever row
        happened to be scanned last decided the outcome. Both orderings here
        must yield the identical result: the live/redispatch-eligible
        (PENDING) row vetoes the terminal classification either way.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-1692-r3-mixed", "sess-1692-r3-mixed"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        terminal_row = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.FAILED,
            session_id=session_id,
            stage=Stage.IMPL,
            disposition="abandoned",
        )
        pending_row = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.PENDING,
            session_id=session_id,
            stage=Stage.IMPL,
        )
        rows = (
            [terminal_row, pending_row]
            if terminal_first
            else [pending_row, terminal_row]
        )
        save_dev_queue(DevQueueStore(tasks=rows))
        sentinel = AutoDevResult.model_validate(_stage_complete_payload())

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome == SentinelRouteOutcome(
            rescued=False,
            routed=False,
            landed_terminal=False,
            task_already_terminal=False,
        )
        events = [
            e
            for e in read_events()
            if e.type == OrchestratorEventType.SENTINEL_RACE_MISS
        ]
        assert events == []

    def test_duplicate_excluded_rows_all_terminal_still_already_terminal(
        self, tmp_config_dir: Path
    ) -> None:
        """Round-3 (#1692): duplicate ALL-terminal excluded rows still
        classify as already-terminal and emit exactly one race-miss event.

        Companion to the mixed-terminal test above -- pins that aggregating
        across duplicate rows didn't accidentally make the terminal case
        harder to satisfy when every excluded match is genuinely terminal.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        ticket_id, session_id = "GH-1692-r3-all-terminal", "sess-1692-r3-all-terminal"
        session = _make_daemon_session(id=session_id, worktree_path=None)
        failed_row = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.FAILED,
            session_id=session_id,
            stage=Stage.IMPL,
            disposition="abandoned",
        )
        cancelled_row = TicketTask(
            ticket_id=ticket_id,
            client="staged-client",
            status=QueueItemStatus.CANCELLED,
            session_id=session_id,
            stage=Stage.IMPL,
            disposition="cancelled",
        )
        save_dev_queue(DevQueueStore(tasks=[failed_row, cancelled_row]))
        sentinel = AutoDevResult.model_validate(_stage_complete_payload())

        outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

        assert outcome == SentinelRouteOutcome(
            rescued=False,
            routed=False,
            landed_terminal=False,
            task_already_terminal=True,
        )
        events = [
            e
            for e in read_events()
            if e.type == OrchestratorEventType.SENTINEL_RACE_MISS
        ]
        assert len(events) == 1
        assert events[0].payload["excluded_status"] == QueueItemStatus.FAILED


class TestRouteBlockedResultCatchAllAttemptCap:
    """GitHub #2405 (ADR-0014 audit): the unrecognized-reason catch-all is
    gated purely by the shared evidence-based attempt cap, never by transcript
    age.

    Replaces #1406's transcript-liveness veto, which let a transcript-age
    comparison decide FAILED vs. PENDING. The catch-all now shares
    ``_requeue_blocked_result_under_cap`` with the deterministic-parse and
    validation_failed branches (#2401): under ``_VALIDATION_FAILED_MAX_ATTEMPTS``
    it re-queues to PENDING and emits ``SENTINEL_BLOCKED_RESULT_REQUEUED``; at
    the cap it lands FAILED/abandoned with ``last_blocked_result`` persisted.
    Every test sweeps transcript age (fresh, around the old liveness window,
    stale, future-dated, unlocatable) to prove it is inert, and pins that the
    retired ``SESSION_SENTINEL_LIVENESS_VETOED`` event is never emitted.
    """

    CATCH_ALL_REASON = "unknown_reason_xyz"

    AGE_SWEEP = pytest.mark.parametrize(
        "age_seconds",
        [
            pytest.param(0, id="age_0"),
            pytest.param(30, id="age_30"),
            pytest.param(TRANSCRIPT_LIVENESS_WINDOW_SECONDS - 1, id="just_inside"),
            pytest.param(TRANSCRIPT_LIVENESS_WINDOW_SECONDS, id="at_window"),
            pytest.param(TRANSCRIPT_LIVENESS_WINDOW_SECONDS + 60, id="stale"),
            pytest.param(-30, id="future_dated"),
            pytest.param(None, id="unlocatable"),
        ],
    )

    def _session_with_transcript_age(
        self,
        tmp_path: Path,
        *,
        session_id: str,
        age_seconds: float | None,
    ) -> Session:
        """Build a DAEMON session whose transcript is ``age_seconds`` old now.

        ``age_seconds=None`` yields a session with no ``worktree_path`` (no
        locatable transcript). Otherwise the transcript mtime is stamped
        relative to wall-clock now -- the routing function takes no clock, so
        a pre-#2405 implementation would judge liveness against
        ``datetime.now(UTC)`` too. ``started_at`` sits an hour earlier so the
        stamped mtime clears ``_project_transcripts_latest_timestamp``'s
        reused-worktree guard (#358/#372).
        """
        if age_seconds is None:
            return _make_daemon_session(id=session_id, worktree_path=None)
        home = Path.home()
        worktree = tmp_path / f"wt-{session_id}"
        now = datetime.now(UTC)
        transcript = _write_salvage_transcript(
            home, worktree, f"csid-{session_id}", _stage_complete_payload()
        )
        mtime = (now - timedelta(seconds=age_seconds)).timestamp()
        os.utime(str(transcript), (mtime, mtime))
        return _make_daemon_session(
            id=session_id,
            worktree_path=worktree,
            surface_ref="fake-short-id",
            started_at=now - timedelta(hours=1),
        )

    def _catch_all_sentinel(self, reason: str = CATCH_ALL_REASON) -> BlockedResult:
        return BlockedResult(
            blocker=Blocker(
                stage="unknown",
                reason=reason,
                details="test: unrecognised reason code",
            )
        )

    def _running_target(self, session: Session, *, attempts: int) -> TicketTask:
        return TicketTask(
            ticket_id="GH-2405-catchall",
            client="staged-client",
            status=QueueItemStatus.RUNNING,
            session_id=session.id,
            stage=Stage.IMPL,
            attempts=attempts,
        )

    @AGE_SWEEP
    @pytest.mark.parametrize(
        "attempts",
        [
            pytest.param(0, id="attempts_0"),
            pytest.param(
                _VALIDATION_FAILED_MAX_ATTEMPTS - 1, id="attempts_cap_minus_1"
            ),
        ],
    )
    def test_catch_all_under_cap_requeues_regardless_of_transcript_age(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        age_seconds: float | None,
        attempts: int,
    ) -> None:
        """Under the cap → PENDING via the shared helper, for every age."""
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        session = self._session_with_transcript_age(
            tmp_path, session_id="sess-2405-under", age_seconds=age_seconds
        )
        target = self._running_target(session, attempts=attempts)
        sentinel = self._catch_all_sentinel()

        routed = _route_blocked_result_to_task(target, session, sentinel)

        assert routed is True
        assert target.status == QueueItemStatus.PENDING
        assert target.session_id is None
        assert target.last_blocked_result is None
        events = read_events()
        assert OrchestratorEventType.SESSION_SENTINEL_LIVENESS_VETOED not in [
            e.type for e in events
        ]
        requeued = [
            e
            for e in events
            if e.type == OrchestratorEventType.SENTINEL_BLOCKED_RESULT_REQUEUED
        ]
        assert len(requeued) == 1
        assert requeued[0].payload == {
            "ticket_id": "GH-2405-catchall",
            "client": "staged-client",
            "session_id": session.id,
            "blocker_reason": self.CATCH_ALL_REASON,
            "attempts": attempts,
            "attempt_cap": _VALIDATION_FAILED_MAX_ATTEMPTS,
        }

    @AGE_SWEEP
    @pytest.mark.parametrize(
        "attempts",
        [
            pytest.param(_VALIDATION_FAILED_MAX_ATTEMPTS, id="attempts_at_cap"),
            pytest.param(_VALIDATION_FAILED_MAX_ATTEMPTS + 1, id="attempts_past_cap"),
        ],
    )
    def test_catch_all_at_cap_lands_failed_regardless_of_transcript_age(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        age_seconds: float | None,
        attempts: int,
    ) -> None:
        """At/past the cap → FAILED/abandoned + last_blocked_result, every age.

        A fresh transcript no longer vetoes the terminal landing (#2405): the
        cap is the only evidence that decides it.
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        session = self._session_with_transcript_age(
            tmp_path,
            session_id="sess-2405-at-cap",
            age_seconds=age_seconds,
        )
        target = self._running_target(session, attempts=attempts)
        sentinel = self._catch_all_sentinel()

        routed = _route_blocked_result_to_task(target, session, sentinel)

        assert routed is False
        assert target.status == QueueItemStatus.FAILED
        assert target.disposition == "abandoned"
        assert target.last_blocked_result == sentinel.model_dump(mode="json")
        event_types = [e.type for e in read_events()]
        assert OrchestratorEventType.SESSION_SENTINEL_LIVENESS_VETOED not in event_types
        assert OrchestratorEventType.SENTINEL_BLOCKED_RESULT_REQUEUED not in event_types

    @pytest.mark.parametrize(
        "reason", ["status_unknown", "multiple_result_blocks", CATCH_ALL_REASON]
    )
    def test_catch_all_reasons_share_requeue_event(
        self, tmp_config_dir: Path, reason: str
    ) -> None:
        """Every catch-all reason carries its own reason on the shared event."""
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        session = _make_daemon_session(id="sess-2405-reasons", worktree_path=None)
        target = self._running_target(session, attempts=1)

        routed = _route_blocked_result_to_task(
            target, session, self._catch_all_sentinel(reason)
        )

        assert routed is True
        requeued = [
            e
            for e in read_events()
            if e.type == OrchestratorEventType.SENTINEL_BLOCKED_RESULT_REQUEUED
        ]
        assert [e.payload["blocker_reason"] for e in requeued] == [reason]

    @pytest.mark.parametrize(
        ("attempts", "expect_status"),
        [
            pytest.param(1, QueueItemStatus.PENDING, id="under_cap"),
            pytest.param(
                _VALIDATION_FAILED_MAX_ATTEMPTS, QueueItemStatus.FAILED, id="at_cap"
            ),
        ],
    )
    def test_apply_sentinel_catch_all_fresh_transcript_follows_cap(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        attempts: int,
        expect_status: QueueItemStatus,
    ) -> None:
        """End-to-end through ``_apply_sentinel_to_task`` with a fresh transcript.

        ``landed_terminal`` (#1273) derives off the cap alone: a fresh
        transcript under the cap re-queues (the daemon is not stopped), and the
        same fresh transcript at the cap lands terminal. The requeue event also
        survives the trip through ``_apply_sentinel_to_task``'s own
        ``dev_queue_lock()`` -- record_event nests _inbox_lock inside it, the
        established safe order (RFC 0008 W1, #978).
        """
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        session = self._session_with_transcript_age(
            tmp_path, session_id="sess-2405-apply", age_seconds=30
        )
        ticket_id = "GH-2405-apply"
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id=ticket_id,
                        client="staged-client",
                        status=QueueItemStatus.RUNNING,
                        session_id=session.id,
                        stage=Stage.IMPL,
                        attempts=attempts,
                    )
                ]
            )
        )

        outcome = _apply_sentinel_to_task(
            ticket_id, session, self._catch_all_sentinel()
        )

        under_cap = expect_status == QueueItemStatus.PENDING
        assert outcome.routed is under_cap
        assert outcome.landed_terminal is not under_cap
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
        assert t.status == expect_status
        event_types = [e.type for e in read_events()]
        assert OrchestratorEventType.SESSION_SENTINEL_LIVENESS_VETOED not in event_types
        assert (
            OrchestratorEventType.SENTINEL_BLOCKED_RESULT_REQUEUED in event_types
        ) is under_cap


def test_validation_failed_cap_still_reads_raw_attempts_not_unproductive(
    tmp_config_dir: Path,
) -> None:
    """#1750 non-interference: the #756 per-stage cap did NOT move counters.

    A worker that keeps emitting an unparseable sentinel may have committed
    real work each time, so it can read as fully productive. If this cap had
    been moved to unproductive_attempts alongside the global ceiling, that
    worker would retry forever. It must still trip off raw ``attempts``.
    """
    write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
    ticket_id, session_id = "GH-1750-vfcap", "sess-1750-vfcap"
    session = _make_daemon_session(id=session_id, worktree_path=None)
    task = TicketTask(
        ticket_id=ticket_id,
        client="staged-client",
        status=QueueItemStatus.RUNNING,
        session_id=session_id,
        stage=Stage.IMPL,
        attempts=_VALIDATION_FAILED_MAX_ATTEMPTS,
        unproductive_attempts=0,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    sentinel = BlockedResult(
        blocker=Blocker(
            stage="unknown",
            reason=BLOCKER_REASON_VALIDATION_FAILED,
            details="test: validation failed at cap, zero unproductive attempts",
        )
    )

    outcome = _apply_sentinel_to_task(ticket_id, session, sentinel)

    assert outcome.routed is False
    t = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
    assert t.status == QueueItemStatus.FAILED
    assert t.disposition == "abandoned"


class TestStageRefusalLatch:
    """The one shared stage-refusal latch (#1149, #2490): read side and write side."""

    def test_unlatched_session_reads_false(self) -> None:
        from cw.reconcile._shared import stage_refusal_latched

        assert stage_refusal_latched(_make_daemon_session()) is False

    def test_non_dict_last_result_reads_false(self) -> None:
        from cw.reconcile._shared import stage_refusal_latched

        sess = _make_daemon_session()
        sess.last_result = None

        assert stage_refusal_latched(sess) is False

    def test_stamp_on_empty_last_result_is_the_single_key_marker(self) -> None:
        from cw.reconcile._shared import stage_refusal_latched, stamp_stage_refusal

        sess = _make_daemon_session()

        stamp_stage_refusal(sess)

        assert sess.last_result == {
            "paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON
        }
        assert stage_refusal_latched(sess) is True

    def test_stamp_merges_into_an_existing_dict_without_clobbering_it(self) -> None:
        from cw.reconcile._shared import stage_refusal_latched, stamp_stage_refusal

        sess = _make_daemon_session()
        sess.last_result = {"paused_status": "silently_idle", "status": "blocked"}

        stamp_stage_refusal(sess)

        assert sess.last_result == {
            "paused_status": "silently_idle",
            "status": "blocked",
            "sentinel_advance_refused": True,
        }
        assert stage_refusal_latched(sess) is True

    def test_another_sweeps_park_marker_alone_is_not_a_latch(self) -> None:
        from cw.reconcile._shared import stage_refusal_latched

        sess = _make_daemon_session()
        sess.last_result = {"paused_status": "silently_idle"}

        assert stage_refusal_latched(sess) is False


class TestFindLiveSessionsForTicket:
    """Roster-keyed ticket liveness independent of TicketTask.session_id (#2275).

    Surface refs are 8-char hex: ``session_daemon_liveness`` only counts a
    ``surface_ref`` as a daemon surface when it matches the short-id shape.
    """

    LIVE_REF = "abcd1234"
    STARTED = datetime(2026, 9, 1, tzinfo=UTC)

    def test_no_session_for_ticket_returns_empty(self) -> None:
        from cw.reconcile import find_live_sessions_for_ticket

        other = _make_daemon_session(
            id="sess-other", name="client-a/auto-dev/T-9", surface_ref=self.LIVE_REF
        )
        state = CwState(sessions=[other])

        assert (
            find_live_sessions_for_ticket(state, "T-1", "client-a", {self.LIVE_REF})
            == []
        )

    def test_session_absent_from_roster_is_not_live(self) -> None:
        from cw.reconcile import find_live_sessions_for_ticket

        sess = _make_daemon_session(surface_ref=self.LIVE_REF)
        state = CwState(sessions=[sess])

        assert find_live_sessions_for_ticket(state, "T-1", "client-a", set()) == []

    @pytest.mark.parametrize(
        ("captured_offset", "found"),
        [(timedelta(seconds=1), True), (None, False)],
        ids=["may-postdate-the-capture", "no-capture-time"],
    )
    def test_session_absent_from_roster_but_may_postdate_the_capture(
        self, captured_offset: timedelta | None, found: bool
    ) -> None:
        """#3334: with a capture time, a ref born after it is admitted even
        though the roster does not list it; ``None`` stays roster-only."""
        from cw.reconcile import find_live_sessions_for_ticket

        sess = _make_daemon_session(
            surface_ref=self.LIVE_REF, started_at=self.STARTED
        ).model_copy(update={"surface_bound_at": self.STARTED})
        state = CwState(sessions=[sess])
        captured_at = (
            None if captured_offset is None else self.STARTED - captured_offset
        )

        live = find_live_sessions_for_ticket(
            state, "T-1", "client-a", set(), roster_captured_at=captured_at
        )

        assert live == ([sess] if found else [])

    def test_stray_live_session_found_without_any_task_binding(
        self, tmp_path: Path
    ) -> None:
        """Core #2275 regression: no dev-queue row points at this session."""
        from cw.reconcile import find_live_sessions_for_ticket

        stray = _mk_headless_daemon_session(
            "T-2275", tmp_path, self.STARTED, surface_ref=self.LIVE_REF
        )
        state = CwState(sessions=[stray])

        live = find_live_sessions_for_ticket(
            state, "T-2275", "client-a", {self.LIVE_REF}
        )

        assert live == [stray]

    def test_same_ticket_id_different_client_excluded(self) -> None:
        from cw.reconcile import find_live_sessions_for_ticket

        foreign = _make_daemon_session(
            client="client-b",
            name="client-b/auto-dev/T-1",
            surface_ref=self.LIVE_REF,
        )
        state = CwState(sessions=[foreign])

        assert (
            find_live_sessions_for_ticket(state, "T-1", "client-a", {self.LIVE_REF})
            == []
        )

    @pytest.mark.parametrize(
        "status", [SessionStatus.COMPLETED, SessionStatus.BACKGROUNDED]
    )
    def test_non_live_status_excluded(self, status: SessionStatus) -> None:
        from cw.reconcile import find_live_sessions_for_ticket

        sess = _make_daemon_session(status=status, surface_ref=self.LIVE_REF)
        state = CwState(sessions=[sess])

        assert (
            find_live_sessions_for_ticket(state, "T-1", "client-a", {self.LIVE_REF})
            == []
        )

    def test_non_auto_dev_session_name_excluded(self) -> None:
        from cw.reconcile import find_live_sessions_for_ticket

        orchestrate = _make_daemon_session(
            name="client-a/orchestrate/T-1", surface_ref=self.LIVE_REF
        )
        state = CwState(sessions=[orchestrate])

        assert (
            find_live_sessions_for_ticket(state, "T-1", "client-a", {self.LIVE_REF})
            == []
        )


class TestFixDispatchRowForSession:
    """#4001: a fix session is joined to its queue row by the fix id only."""

    def test_matches_by_fix_id_and_client(self) -> None:
        session = _make_daemon_session(name="client-a/fix-T-1", client="client-a")
        row = _make_ticket_task(
            ticket_id="T-1",
            client="client-a",
            stage=Stage.REVIEW,
            fix_dispatch_session_id=session.id,
        )
        assert fix_dispatch_row_for_session(session, [row]) is row

    def test_client_mismatch_returns_none(self) -> None:
        session = _make_daemon_session(name="client-a/fix-T-1", client="client-a")
        row = _make_ticket_task(
            ticket_id="T-1", client="client-b", fix_dispatch_session_id=session.id
        )
        assert fix_dispatch_row_for_session(session, [row]) is None

    def test_session_id_binding_alone_does_not_match(self) -> None:
        session = _make_daemon_session(name="client-a/impl", client="client-a")
        row = _make_ticket_task(
            ticket_id="T-1", client="client-a", session_id=session.id
        )
        assert fix_dispatch_row_for_session(session, [row]) is None

    def test_unset_fix_id_returns_none(self) -> None:
        session = _make_daemon_session(name="client-a/fix-T-1", client="client-a")
        row = _make_ticket_task(ticket_id="T-1", client="client-a")
        assert fix_dispatch_row_for_session(session, [row]) is None

    def test_empty_iterable_returns_none(self) -> None:
        session = _make_daemon_session(name="client-a/fix-T-1", client="client-a")
        assert fix_dispatch_row_for_session(session, []) is None

    def test_picks_matching_row_among_several(self) -> None:
        session = _make_daemon_session(name="client-a/fix-T-2", client="client-a")
        other = _make_ticket_task(
            ticket_id="T-1", client="client-a", fix_dispatch_session_id="other-sess"
        )
        match = _make_ticket_task(
            ticket_id="T-2", client="client-a", fix_dispatch_session_id=session.id
        )
        assert fix_dispatch_row_for_session(session, [other, match]) is match


class TestApplySentinelToTaskAccumulateUsage:
    """#4101 (RFC 0022 M1, R15): ``accumulate_usage`` adds the prepared tokens
    to the matched row once, under the queue lock, in the same save.

    The accumulated usage is ``_usage(100, 10)``, so ``N = 110``. Each case
    reloads the queue, so it proves the add was persisted by the one
    ``save_dev_queue``.
    """

    _N = 110

    @staticmethod
    def _seed_running(
        session_id: str,
        *,
        stage: Stage = Stage.IMPL,
        attempts: int = 0,
        status: QueueItemStatus = QueueItemStatus.RUNNING,
        total_tokens: int | None = None,
    ) -> None:
        write_clients_yaml(staged_client("staged-client", sentinel_mismatch_veto=True))
        task = _make_ticket_task(
            ticket_id="GH-4101",
            client="staged-client",
            status=status,
            session_id=session_id,
            stage=stage,
            attempts=attempts,
            total_tokens=total_tokens,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

    @staticmethod
    def _row() -> TicketTask:
        return next(t for t in load_dev_queue().tasks if t.ticket_id == "GH-4101")

    @staticmethod
    def _stage_complete() -> AutoDevResult:
        payload = _stage_complete_payload()
        payload["ticket_id"] = "GH-4101"
        return AutoDevResult.model_validate(payload)

    @staticmethod
    def _schema_blocked() -> BlockedResult:
        return BlockedResult(
            blocker=Blocker(
                stage="unknown",
                reason=BLOCKER_REASON_SCHEMA_VERSION_UNSUPPORTED,
                details="test: unsupported schema_version",
            )
        )

    def test_forward_advance_counts_the_tokens(self, tmp_config_dir: Path) -> None:
        self._seed_running("sess-4101")
        session = _make_daemon_session(id="sess-4101", worktree_path=None)

        _apply_sentinel_to_task(
            "GH-4101", session, self._stage_complete(), accumulate_usage=_usage(100, 10)
        )

        row = self._row()
        assert row.status == QueueItemStatus.PENDING
        assert row.stage == Stage.REVIEW
        assert row.session_id is None
        assert row.total_tokens == self._N

    def test_existing_total_is_added_to_not_replaced(
        self, tmp_config_dir: Path
    ) -> None:
        self._seed_running("sess-4101", total_tokens=1000)
        session = _make_daemon_session(id="sess-4101", worktree_path=None)

        _apply_sentinel_to_task(
            "GH-4101", session, self._stage_complete(), accumulate_usage=_usage(100, 10)
        )

        assert self._row().total_tokens == 1000 + self._N

    def test_blocked_result_requeue_to_pending_counts_the_tokens(
        self, tmp_config_dir: Path
    ) -> None:
        self._seed_running("sess-4101", attempts=1)
        session = _make_daemon_session(id="sess-4101", worktree_path=None)

        outcome = _apply_sentinel_to_task(
            "GH-4101", session, self._schema_blocked(), accumulate_usage=_usage(100, 10)
        )

        assert outcome.routed is True
        row = self._row()
        assert row.status == QueueItemStatus.PENDING
        assert row.session_id is None
        assert row.total_tokens == self._N

    def test_blocked_result_landing_failed_counts_the_tokens(
        self, tmp_config_dir: Path
    ) -> None:
        self._seed_running("sess-4101", attempts=_VALIDATION_FAILED_MAX_ATTEMPTS)
        session = _make_daemon_session(id="sess-4101", worktree_path=None)

        outcome = _apply_sentinel_to_task(
            "GH-4101", session, self._schema_blocked(), accumulate_usage=_usage(100, 10)
        )

        assert outcome.landed_terminal is True
        assert outcome.routed is False
        row = self._row()
        assert row.status == QueueItemStatus.FAILED
        assert row.total_tokens == self._N

    def test_rescue_of_a_parked_row_counts_the_tokens(
        self, tmp_config_dir: Path
    ) -> None:
        self._seed_running("sess-4101", status=QueueItemStatus.BLOCKED_ON_USER)
        session = _make_daemon_session(id="sess-4101", worktree_path=None)

        outcome = _apply_sentinel_to_task(
            "GH-4101", session, self._stage_complete(), accumulate_usage=_usage(100, 10)
        )

        assert outcome.rescued is True
        assert self._row().total_tokens == self._N

    def test_stage_mismatch_refusal_counts_nothing(self, tmp_config_dir: Path) -> None:
        self._seed_running("sess-4101", stage=Stage.REVIEW)
        session = _make_daemon_session(id="sess-4101", worktree_path=None)

        outcome = _apply_sentinel_to_task(
            "GH-4101", session, self._stage_complete(), accumulate_usage=_usage(100, 10)
        )

        assert outcome.stage_refused is True
        row = self._row()
        assert row.status == QueueItemStatus.RUNNING
        assert row.total_tokens is None

    def test_late_blocked_result_against_a_parked_row_counts_nothing(
        self, tmp_config_dir: Path
    ) -> None:
        self._seed_running("sess-4101", status=QueueItemStatus.BLOCKED_ON_USER)
        session = _make_daemon_session(id="sess-4101", worktree_path=None)

        outcome = _apply_sentinel_to_task(
            "GH-4101", session, self._schema_blocked(), accumulate_usage=_usage(100, 10)
        )

        assert outcome.rescued is False
        row = self._row()
        assert row.status == QueueItemStatus.BLOCKED_ON_USER
        assert row.total_tokens is None

    def test_default_none_leaves_the_total_untouched(
        self, tmp_config_dir: Path
    ) -> None:
        self._seed_running("sess-4101")
        session = _make_daemon_session(id="sess-4101", worktree_path=None)

        _apply_sentinel_to_task("GH-4101", session, self._stage_complete())

        assert self._row().status == QueueItemStatus.PENDING
        assert self._row().total_tokens is None

    def test_before_persist_false_persists_and_counts_nothing(
        self, tmp_config_dir: Path
    ) -> None:
        self._seed_running("sess-4101")
        session = _make_daemon_session(id="sess-4101", worktree_path=None)

        _apply_sentinel_to_task(
            "GH-4101",
            session,
            self._stage_complete(),
            before_persist=lambda: False,
            accumulate_usage=_usage(100, 10),
        )

        row = self._row()
        assert row.status == QueueItemStatus.RUNNING
        assert row.total_tokens is None

    def test_lookup_miss_counts_nothing(self, tmp_config_dir: Path) -> None:
        self._seed_running("sess-other")
        session = _make_daemon_session(id="sess-4101", worktree_path=None)

        _apply_sentinel_to_task(
            "GH-4101", session, self._stage_complete(), accumulate_usage=_usage(100, 10)
        )

        assert self._row().total_tokens is None

    def test_unavailable_usage_adds_nothing_and_keeps_the_total(
        self, tmp_config_dir: Path
    ) -> None:
        self._seed_running("sess-4101", total_tokens=7)
        session = _make_daemon_session(id="sess-4101", worktree_path=None)

        _apply_sentinel_to_task(
            "GH-4101",
            session,
            self._stage_complete(),
            accumulate_usage=SessionUsage(state=UsageState.UNAVAILABLE),
        )

        assert self._row().status == QueueItemStatus.PENDING
        assert self._row().total_tokens == 7

    def test_a_second_routing_against_the_advanced_row_cannot_count_again(
        self, tmp_config_dir: Path
    ) -> None:
        self._seed_running("sess-4101")
        session = _make_daemon_session(id="sess-4101", worktree_path=None)
        sentinel = self._stage_complete()
        _apply_sentinel_to_task(
            "GH-4101", session, sentinel, accumulate_usage=_usage(100, 10)
        )

        _apply_sentinel_to_task(
            "GH-4101", session, sentinel, accumulate_usage=_usage(100, 10)
        )

        assert self._row().total_tokens == self._N

    def test_no_load_state_runs_under_the_queue_lock(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._seed_running("sess-4101")
        session = _make_daemon_session(id="sess-4101", worktree_path=None)

        def _boom(*_args: object, **_kwargs: object) -> object:
            msg = "load_state must not run under the queue lock"
            raise AssertionError(msg)

        monkeypatch.setattr("cw.dispatch.routing.cost.load_state", _boom)

        _apply_sentinel_to_task(
            "GH-4101", session, self._stage_complete(), accumulate_usage=_usage(100, 10)
        )

        assert self._row().total_tokens == self._N
