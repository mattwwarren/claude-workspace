"""``cw.ticket_view``: the per-ticket view builder and renderer (#2691).

Also covers the ``TicketView`` output model (``cw.models.ticket_view``) and the
``cw.orchestrate.client_tick_snapshots`` wrapper the builder reads ticks through.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
import yaml
from freezegun import freeze_time

import cw.ticket_view
from cw.codex_review import CODEX_MUST_FIX_FINDINGS
from cw.config import (
    get_effective_client,
    load_orchestrator_config,
    orchestrator_config_file,
)
from cw.dev_queue.dispositions import (
    _PRE_DISPATCH_STALE_PR_REASON,
    ADOPT_PR_STATE_UNKNOWN_DISPOSITION,
    ADOPTED_HEAD_DRIFT_DISPOSITION,
    LEGACY_ADOPT_PR_NOT_GREEN_DISPOSITION,
    STALE_DISPATCH_GATE_DISPOSITION,
)
from cw.dev_queue.lifecycle import transition_task_status
from cw.events import record_event
from cw.exceptions import CwError
from cw.models import (
    DEFAULT_LANE,
    DevQueueStore,
    LaneConcurrencyOverride,
    LastResultSource,
    LivenessBucket,
    MustFixOverride,
    OrchestratorConfig,
    OrchestratorEvent,
    OrchestratorEventType,
    PrState,
    QueueItemStatus,
    SessionStatus,
    Stage,
)
from cw.models.enums import PipelinePosition
from cw.models.ticket_view import TicketView
from cw.orchestrate import _latest_tick_by_client, client_tick_snapshots
from cw.tick_snapshot import record_client_tick
from cw.ticket_view import (
    NextCommandFacts,
    ViewSources,
    build_ticket_view,
    find_ticket_clients,
    next_command_facts,
    other_row_count,
    render_ticket_view,
    resolve_human_opt_in,
    resolve_view_client,
)
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    bound_session_for,
    install_acme_client,
    make_task,
    patch_roster,
    seed_queue,
    write_lane_client,
    write_lane_override,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import Session, TicketTask


_C = ACME
_T = ACME_TICKET
_NOW = datetime(2026, 10, 15, 18, 0, 0, tzinfo=UTC)
_SURFACE = "a1b2c3d4"
_PR_URL = "https://github.com/o/r/pull/123"
_FINGERPRINT = "3fa2c1d9e0b4" + "0" * 52
_HEAD = "0123456789abcdef0123456789abcdef01234567"

_TEXT_KEYS = [
    "ticket",
    "client",
    "status",
    "stage",
    "disposition",
    "reason",
    "blocked_on_pr",
    "details",
    "lane",
    "priority",
    "attempts",
    "unproductive_attempts",
    "attempt_ceiling",
    "session",
    "attention",
    "fix_agent",
    "last_result",
    "pr",
    "auto_merge_rearm_pr",
    "auto_merge_rearm_owed_since",
    "stage_base_ref",
    "base_branch",
    "skip_reason",
    "approval",
    "attestation",
    "large_tier_release",
    "scope_decision",
    "other_rows",
    "next",
]

_DOCUMENTED_FIELDS = {
    "schema_version",
    "ticket_id",
    "client",
    "status",
    "stage",
    "disposition",
    "blocked_reason",
    "blocked_on_pr",
    "blocked_on_repo",
    "blocker_details",
    "advisory_note",
    "lane",
    "priority",
    "scope_hint",
    "attempts",
    "unproductive_attempts",
    "attempt_ceiling",
    "session",
    "last_result",
    "pr",
    "auto_merge_rearm_pr_url",
    "auto_merge_rearm_owed_at",
    "stage_base_ref",
    "base_branch",
    "dispatch",
    "approval",
    "large_tier_release",
    "other_rows",
    "created_at",
    "completed_at",
    "next",
    "scope_decision",
    "fix_agent",
}


@pytest.fixture(autouse=True)
def _acme(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_acme_client(tmp_path, monkeypatch, lanes=(DEFAULT_LANE,))


def _build(ticket: str = _T, client: str = _C) -> TicketView:
    return build_ticket_view(ticket, client, now=_NOW, sources=ViewSources())


def _text(view: TicketView) -> str:
    return render_ticket_view(view, now=_NOW)


def _line(text: str, key: str) -> str:
    """The single ``key: value`` line for *key*."""
    matches = [ln for ln in text.splitlines() if ln.startswith(f"{key}:")]
    assert len(matches) == 1, f"{key}: {matches}"
    return matches[0]


def _tick(at: datetime, **payload: object) -> None:
    with freeze_time(at):
        record_event(OrchestratorEventType.DISPATCH_TICK, {"client": _C, **payload})


class TestFullPopulation:
    def test_blocker_details_are_verbatim_and_untruncated(self) -> None:
        details = "line one\n" + "x" * 600 + "\nline three"
        task = make_task(
            status=QueueItemStatus.BLOCKED_ON_USER,
            stage=Stage.PLAN,
            session_id="sess-1",
            blocked_reason="tool_denied",
            disposition="awaiting_operator",
            stage_base_ref="9fceb02",
        )
        session = bound_session_for(
            task,
            surface_ref=_SURFACE,
            last_result={
                "status": "blocked",
                "blocker": {
                    "stage": "plan",
                    "reason": "tool_denied",
                    "details": details,
                },
            },
            last_result_source=LastResultSource.STOP_HOOK_HARVEST,
            completed_at=_NOW - timedelta(minutes=5),
        )
        seed_queue([task], [session])

        view = _build()
        text = _text(view)

        assert view.blocker_details == details
        assert view.blocked_reason == "tool_denied"
        assert "details: line one" in text.splitlines()
        assert "  " + "x" * 600 in text.splitlines()
        assert "  line three" in text.splitlines()
        assert "…" not in text
        assert "..." not in text
        assert _line(text, "reason") == "reason: tool_denied"
        assert _line(text, "stage_base_ref") == "stage_base_ref: 9fceb02"
        assert _line(text, "last_result") == (
            "last_result: blocked (source=stop_hook_harvest) at 2026-10-15T17:55:00Z"
        )
        assert view.last_result is not None
        assert view.last_result.at == _NOW - timedelta(minutes=5)

    def test_advisory_note_shows_when_no_blocked_reason(self) -> None:
        seed_queue(
            [make_task(status=QueueItemStatus.RUNNING, advisory_note="slow but alive")]
        )
        view = _build()
        assert view.advisory_note == "slow but alive"
        assert _line(_text(view), "reason") == "reason: slow but alive (advisory)"


class TestAttemptCeiling:
    def test_lane_override(self, tmp_path: Path) -> None:
        write_lane_client(_C, tmp_path / "ws", attempt_ceiling=3)
        seed_queue([make_task(attempts=2, unproductive_attempts=1)])
        view = _build()
        text = _text(view)
        assert (view.attempts, view.unproductive_attempts) == (2, 1)
        assert view.attempt_ceiling == 3
        assert _line(text, "attempts") == "attempts: 2"
        assert _line(text, "unproductive_attempts") == "unproductive_attempts: 1"
        assert _line(text, "attempt_ceiling") == "attempt_ceiling: 3"

    def test_lane_disables_ceiling(self, tmp_path: Path) -> None:
        write_lane_client(_C, tmp_path / "ws", attempt_ceiling=False)
        seed_queue([make_task()])
        view = _build()
        assert view.attempt_ceiling is None
        assert _line(_text(view), "attempt_ceiling") == "attempt_ceiling: none"

    def test_global_fallback(self) -> None:
        seed_queue([make_task()])
        expected = load_orchestrator_config().global_attempt_ceiling
        assert _build().attempt_ceiling == expected


class TestPr:
    def test_hydrated_pr(self) -> None:
        hydrated = datetime(2026, 10, 15, 17, 30, tzinfo=UTC)
        seed_queue(
            [
                make_task(
                    status=QueueItemStatus.COMPLETED,
                    pr_url=_PR_URL,
                    pr_state=PrState(
                        state="OPEN", mergeable="MERGEABLE", hydrated_at=hydrated
                    ),
                )
            ]
        )
        view = _build()
        assert view.pr is not None
        assert view.pr.number == 123
        assert (view.pr.state, view.pr.mergeable) == ("OPEN", "MERGEABLE")
        assert view.pr.hydrated_at == hydrated
        assert _line(_text(view), "pr") == (
            f"pr: #123 {_PR_URL} state=OPEN mergeable=MERGEABLE"
            " hydrated=2026-10-15T17:30:00Z"
        )

    def test_unhydrated_pr(self) -> None:
        seed_queue([make_task(status=QueueItemStatus.COMPLETED, pr_url=_PR_URL)])
        view = _build()
        assert view.pr is not None
        assert view.pr.hydrated_at is None
        assert view.pr.state is None
        assert _line(_text(view), "pr") == f"pr: #123 {_PR_URL} hydrated: no"

    def test_unparseable_pr_url_has_no_number(self) -> None:
        seed_queue([make_task(status=QueueItemStatus.COMPLETED, pr_url="not-a-pr")])
        view = _build()
        assert view.pr is not None
        assert view.pr.number is None
        assert _line(_text(view), "pr") == "pr: - not-a-pr hydrated: no"

    def test_no_pr(self) -> None:
        seed_queue([make_task()])
        view = _build()
        assert view.pr is None
        assert _line(_text(view), "pr") == "pr: -"

    def test_stale_dispatch_gate_park_shows_its_recorded_pr(self) -> None:
        """A #2740 gate park prints the open PR it recorded, not ``pr: -``."""
        seed_queue(
            [
                make_task(
                    status=QueueItemStatus.BLOCKED_ON_USER,
                    stage=Stage.PLAN,
                    disposition=STALE_DISPATCH_GATE_DISPOSITION,
                    blocked_reason=_PRE_DISPATCH_STALE_PR_REASON,
                    pr_url=_PR_URL,
                )
            ]
        )
        view = _build()
        assert view.pr is not None
        assert view.pr.number == 123
        assert _line(_text(view), "pr") == f"pr: #123 {_PR_URL} hydrated: no"

    @pytest.mark.parametrize(
        "disposition",
        [
            ADOPTED_HEAD_DRIFT_DISPOSITION,
            LEGACY_ADOPT_PR_NOT_GREEN_DISPOSITION,
            ADOPT_PR_STATE_UNKNOWN_DISPOSITION,
        ],
    )
    def test_adopted_park_shows_its_recorded_pr(self, disposition: str) -> None:
        """An RFC 0016 adoption park (#2943) keeps and prints its adopted PR."""
        task = make_task(
            stage=Stage.REVIEW,
            branch="feature/ext-pr",
            adopted_head_sha="a" * 40,
            adopted_pr_url=_PR_URL,
            pr_url=_PR_URL,
        )
        transition_task_status(
            task, QueueItemStatus.BLOCKED_ON_USER, disposition=disposition
        )
        seed_queue([task])
        view = _build()
        assert view.pr is not None
        assert view.pr.number == 123
        assert _line(_text(view), "pr") == f"pr: #123 {_PR_URL} hydrated: no"

    def test_no_subprocess_launched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seed_queue([make_task(status=QueueItemStatus.COMPLETED, pr_url=_PR_URL)])

        def _boom(*_a: object, **_kw: object) -> object:
            msg = "the view must not launch a subprocess"
            raise AssertionError(msg)

        monkeypatch.setattr(subprocess, "run", _boom)
        monkeypatch.setattr(subprocess, "Popen", _boom)
        assert _build().pr is not None


class TestApproval:
    def test_plan_approval_renders_unrecorded_approver(self) -> None:
        approved = datetime(2026, 10, 15, 17, 40, tzinfo=UTC)
        seed_queue(
            [
                make_task(
                    plan_approved_at=approved,
                    plan_approved_fingerprint=_FINGERPRINT,
                )
            ]
        )
        view = _build()
        assert view.approval is not None
        assert view.approval.plan_approved_at == approved
        assert view.approval.plan_approved_fingerprint == _FINGERPRINT
        assert _line(_text(view), "approval") == (
            "approval: plan approved 2026-10-15T17:40:00Z; approver: not recorded;"
            " draft=3fa2c1d9e0b4"
        )

    def test_must_fix_override_renders_actor_reason_time(self) -> None:
        recorded = datetime(2026, 10, 15, 17, 45, tzinfo=UTC)
        override = MustFixOverride(
            actor="alice",
            reason="false positive",
            reviewed_sha="a" * 40,
            finding_ids=[("f", "x")],
            recorded_at=recorded,
        )
        seed_queue([make_task(must_fix_override=override)])
        view = _build()
        assert view.approval is not None
        assert view.approval.must_fix_override is not None
        assert view.approval.must_fix_override.actor == "alice"
        assert _line(_text(view), "approval") == (
            "approval: must-fix override by alice at 2026-10-15T17:45:00Z:"
            " false positive"
        )

    def test_scope_drift_grant(self) -> None:
        seed_queue(
            [
                make_task(
                    scope_drift_approved_extra_files=["a.py", "b.py"],
                    scope_drift_approved_head=_HEAD,
                )
            ]
        )
        view = _build()
        assert view.approval is not None
        assert view.approval.scope_drift_approved_extra_files == ["a.py", "b.py"]
        assert view.approval.scope_drift_approved_head == _HEAD
        assert _line(_text(view), "approval") == (
            "approval: scope-drift grant: files=a.py,b.py head=0123456789ab"
        )

    def test_no_approval(self) -> None:
        seed_queue([make_task()])
        view = _build()
        assert view.approval is None
        assert _line(_text(view), "approval") == (
            "approval: - (no row-side approval recorded; tracker-comment approvals"
            " are not mirrored)"
        )
        assert _line(_text(view), "attestation") == "attestation: -"

    def test_attestation_only_row_prints_both_lines(self) -> None:
        """#3040: an attestation-only approval prints ``approval: -`` (not blank)."""
        from tests._review_attestation_helpers import attestation_for

        att = attestation_for("ab" * 20, engine="code-review", reviewer_backend="codex")
        seed_queue([make_task(review_attestation=att)])
        view = _build()
        assert view.approval is not None
        assert view.approval.review_attestation is not None
        assert view.approval.review_attestation.model_dump() == {
            "head_sha": "ab" * 20,
            "engine": "code-review",
            "reviewer_backend": "codex",
        }
        text = _text(view)
        assert _line(text, "approval").startswith("approval: - (no row-side approval")
        assert _line(text, "attestation") == (
            "attestation: abababababab engine=code-review backend=codex"
        )

    def test_engineless_attestation_prints_dash_engine(self) -> None:
        from tests._review_attestation_helpers import attestation_for

        seed_queue([make_task(review_attestation=attestation_for("c" * 40))])
        assert _line(_text(_build()), "attestation") == (
            "attestation: cccccccccccc engine=- backend=claude-native"
        )


class TestLargeTierReleaseLine:
    """#4209: ``show`` names the release mode, where it came from, and the rule."""

    def _client(
        self,
        tmp_path: Path,
        *,
        lane_release: str | None = None,
        client_release: str | None = None,
    ) -> None:
        lane: dict[str, object] = {"name": DEFAULT_LANE}
        if lane_release is not None:
            lane["large_tier_release"] = lane_release
        extra: dict[str, object] = (
            {} if client_release is None else {"large_tier_release": client_release}
        )
        write_clients_yaml(
            ClientSpec(_C, tmp_path / "ws", lanes=[lane], extra=extra),
            ensure_workspaces=True,
        )

    def test_default_lane_prints_approval_default(self) -> None:
        seed_queue([make_task()])
        view = _build()
        assert view.large_tier_release is not None
        assert view.large_tier_release.model_dump() == {
            "mode": "approval",
            "source": "default",
            "last_rule": None,
        }
        assert _line(_text(view), "large_tier_release") == (
            "large_tier_release: approval (default) rule=-"
        )

    def test_lane_setting_names_the_lane(self, tmp_path: Path) -> None:
        self._client(tmp_path, lane_release="attestation")
        seed_queue([make_task()])
        assert _line(_text(_build()), "large_tier_release") == (
            "large_tier_release: attestation (lane) rule=-"
        )

    def test_client_default_names_the_client(self, tmp_path: Path) -> None:
        self._client(tmp_path, client_release="off")
        seed_queue([make_task()])
        assert _line(_text(_build()), "large_tier_release") == (
            "large_tier_release: off (client) rule=-"
        )

    def test_lane_setting_wins_over_client_default(self, tmp_path: Path) -> None:
        self._client(tmp_path, lane_release="approval", client_release="off")
        seed_queue([make_task()])
        assert _line(_text(_build()), "large_tier_release") == (
            "large_tier_release: approval (lane) rule=-"
        )

    @pytest.mark.parametrize(
        ("friction", "shown"),
        [
            (["x", "large_tier_rule: attestation_valid"], "attestation_valid"),
            (
                ["large_tier_rule: park_missing", "large_tier_rule: park_stale"],
                "park_stale",
            ),
            (["review_approval_check: missing"], "-"),
        ],
    )
    def test_last_rule_comes_from_the_last_results_friction(
        self, tmp_path: Path, friction: list[str], shown: str
    ) -> None:
        self._client(tmp_path, lane_release="attestation")
        task = make_task(session_id="sess-1")
        session = bound_session_for(
            task,
            surface_ref=_SURFACE,
            last_result={"status": "blocked", "friction_highlights": friction},
            last_result_source=LastResultSource.STOP_HOOK_HARVEST,
            completed_at=_NOW - timedelta(minutes=5),
        )
        seed_queue([task], [session])
        assert _line(_text(_build()), "large_tier_release") == (
            f"large_tier_release: attestation (lane) rule={shown}"
        )


class TestSkipReasonPrecedence:
    def test_row_backoff(self) -> None:
        until = _NOW + timedelta(minutes=5)
        seed_queue([make_task(next_eligible_at=until)])
        view = _build()
        assert view.dispatch is not None
        assert view.dispatch.skip_reason == "spawn_error_backoff"
        assert view.dispatch.source == "row"
        assert view.dispatch.backoff_until == until
        assert _line(_text(view), "skip_reason") == (
            "skip_reason: spawn_error_backoff (source=row, until 2026-10-15T18:05:00Z)"
        )

    def test_row_attempt_cap(self, tmp_path: Path) -> None:
        write_lane_client(_C, tmp_path / "ws", attempt_ceiling=2)
        seed_queue([make_task(unproductive_attempts=2)])
        view = _build()
        assert view.dispatch is not None
        assert view.dispatch.skip_reason == "attempt_cap_blocked"
        assert view.dispatch.source == "row"
        assert _line(_text(view), "skip_reason") == (
            "skip_reason: attempt_cap_blocked"
            " (source=row, unproductive attempts at ceiling)"
        )

    def test_row_lane_circuit_paused(self) -> None:
        write_lane_override(_C, "default", paused=True, consecutive_spawn_errors=3)
        seed_queue([make_task()])
        view = _build()
        assert view.dispatch is not None
        assert view.dispatch.skip_reason == "lane_circuit_paused"
        assert view.dispatch.source == "row"
        assert view.dispatch.lane_paused is True
        # A breaker pause is already the reason: no extra [lane paused] tag.
        assert _line(_text(view), "skip_reason") == (
            "skip_reason: lane_circuit_paused"
            " (source=row, lane paused by its circuit breaker)"
        )

    def test_config_paused_lane_with_tripped_breaker(self, tmp_path: Path) -> None:
        write_lane_client(_C, tmp_path / "ws", paused=True)
        write_lane_override(_C, "default", paused=None, consecutive_spawn_errors=3)
        seed_queue([make_task()])
        view = _build()
        assert view.dispatch is not None
        assert view.dispatch.skip_reason == "lane_circuit_paused"

    def test_operator_pause_without_tripped_breaker(self, tmp_path: Path) -> None:
        write_lane_client(_C, tmp_path / "ws", paused=True)
        seed_queue([make_task()])
        view = _build()
        assert view.dispatch is not None
        assert view.dispatch.skip_reason is None
        assert view.dispatch.lane_paused is True
        assert "lane paused" in _line(_text(view), "skip_reason")

    def test_tripped_breaker_on_unpaused_lane(self) -> None:
        write_lane_override(_C, "default", paused=None, consecutive_spawn_errors=5)
        seed_queue([make_task()])
        view = _build()
        assert view.dispatch is not None
        assert view.dispatch.skip_reason is None
        assert view.dispatch.lane_paused is False

    def test_row_lane_circuit_paused_carries_a_legacy_lane_pause(self) -> None:
        write_lane_override(_C, "default", paused=True, consecutive_spawn_errors=3)
        seed_queue([make_task()])
        view = _build()
        assert view.dispatch is not None
        assert view.dispatch.lane_pause is not None
        assert view.dispatch.lane_pause.source == "legacy"

    def test_per_ticket_event_beats_client_snapshot(self) -> None:
        seed_queue([make_task()])
        _tick(
            _NOW - timedelta(seconds=30),
            ticket_id=_T,
            claimed=0,
            skip_reason="worktree_occupied",
        )
        _tick(_NOW - timedelta(seconds=10), skip_reason="cap_full", cap=2)
        view = _build()
        assert view.dispatch is not None
        assert view.dispatch.skip_reason == "worktree_occupied"
        assert view.dispatch.source == "event"
        assert view.dispatch.as_of == _NOW - timedelta(seconds=30)
        assert view.dispatch.stale is False
        assert _line(_text(view), "skip_reason") == (
            "skip_reason: worktree_occupied (source=event, 30s ago)"
        )

    def test_stale_per_ticket_event(self) -> None:
        seed_queue([make_task()])
        _tick(
            _NOW - timedelta(seconds=600),
            ticket_id=_T,
            claimed=0,
            skip_reason="worktree_occupied",
        )
        view = _build()
        assert view.dispatch is not None
        assert view.dispatch.source == "event"
        assert view.dispatch.stale is True
        assert "stale" in _line(_text(view), "skip_reason")

    def test_event_for_same_ticket_in_other_client_is_ignored(self) -> None:
        seed_queue([make_task()])
        with freeze_time(_NOW - timedelta(seconds=30)):
            record_event(
                OrchestratorEventType.DISPATCH_TICK,
                {
                    "client": "other",
                    "ticket_id": _T,
                    "skip_reason": "worktree_occupied",
                },
            )
        view = _build()
        assert view.dispatch is not None
        assert view.dispatch.skip_reason is None
        assert view.dispatch.source == "none"

    def test_client_snapshot(self) -> None:
        seed_queue([make_task()])
        _tick(
            _NOW - timedelta(seconds=42),
            claimed=0,
            pending=1,
            running=1,
            cap=2,
            skip_reason="lane_cap_blocked",
            lanes={
                "default": {
                    "claimed": 0,
                    "pending": 1,
                    "running": 1,
                    "blocked": 0,
                    "signoff": 0,
                }
            },
            lane_occupants={"default": [{"ticket_id": "ACM-7", "status": "running"}]},
        )
        view = _build()
        assert view.dispatch is not None
        assert view.dispatch.skip_reason == "lane_cap_blocked"
        assert view.dispatch.source == "last_tick"
        assert view.dispatch.stale is False
        assert view.dispatch.lane_stats is not None
        assert view.dispatch.lane_stats["running"] == 1
        assert view.dispatch.lane_occupants == [
            {"ticket_id": "ACM-7", "status": "running"}
        ]
        assert _line(_text(view), "skip_reason") == (
            "skip_reason: lane_cap_blocked (source=last_tick, 42s ago, client-wide;"
            " lane default: pending=1 running=1 blocked=0 signoff=0;"
            " occupants: ACM-7 (running))"
        )

    def test_stale_client_snapshot(self) -> None:
        seed_queue([make_task()])
        _tick(_NOW - timedelta(seconds=600), skip_reason="cap_full", cap=2)
        view = _build()
        assert view.dispatch is not None
        assert view.dispatch.source == "last_tick"
        assert view.dispatch.stale is True
        assert view.dispatch.lane_stats is None
        assert "stale" in _line(_text(view), "skip_reason")

    def test_idle_client_snapshot_is_fresh(self) -> None:
        """A suppressed idle tick (#4026) still refreshes the client snapshot."""
        seed_queue([make_task()])
        idle: dict[str, object] = {
            "client": _C,
            "claimed": 0,
            "pending": 0,
            "running": 0,
            "cap": 2,
            "skip_reason": "no_pending",
            "occupied": 0,
        }
        with freeze_time(_NOW - timedelta(seconds=600)):
            assert record_client_tick(idle) is True
        with freeze_time(_NOW - timedelta(seconds=15)):
            assert record_client_tick(idle) is False
        view = _build()
        assert view.dispatch is not None
        assert view.dispatch.source == "last_tick"
        assert view.dispatch.as_of == _NOW - timedelta(seconds=15)
        assert view.dispatch.stale is False

    def test_nothing_known(self) -> None:
        seed_queue([make_task()])
        view = _build()
        assert view.dispatch is not None
        assert view.dispatch.skip_reason is None
        assert view.dispatch.source == "none"
        assert _line(_text(view), "skip_reason") == "skip_reason: -"

    @pytest.mark.parametrize(
        "status",
        [s for s in QueueItemStatus if s is not QueueItemStatus.PENDING],
    )
    def test_non_pending_rows_have_no_dispatch(self, status: QueueItemStatus) -> None:
        seed_queue(
            [make_task(status=status, next_eligible_at=_NOW + timedelta(hours=1))]
        )
        view = _build()
        assert view.dispatch is None
        assert _line(_text(view), "skip_reason") == "skip_reason: -"


class TestSessionLiveness:
    def _seed_running(self, **session_overrides: object) -> None:
        task = make_task(status=QueueItemStatus.RUNNING, session_id="sess-1")
        session = bound_session_for(task, surface_ref=_SURFACE, **session_overrides)
        seed_queue([task], [session])

    def test_in_roster(self, monkeypatch: pytest.MonkeyPatch) -> None:
        patch_roster(monkeypatch, {_SURFACE})
        self._seed_running()
        view = _build()
        assert view.session is not None
        assert view.session.in_roster is True
        assert _line(_text(view), "session") == (
            "session: sess-1 (active, liveness=live, in_roster=yes)"
        )

    def test_missing_from_roster(self) -> None:
        self._seed_running()
        view = _build()
        assert view.session is not None
        assert view.session.in_roster is False
        assert "in_roster=no" in _line(_text(view), "session")

    def test_roster_unreadable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        patch_roster(monkeypatch, None)
        self._seed_running()
        view = _build()
        assert view.session is not None
        assert view.session.in_roster is None
        line = _line(_text(view), "session")
        assert "in_roster=unknown" in line
        assert "roster: unreadable" in line

    def test_no_session_bound(self) -> None:
        seed_queue([make_task()])
        view = _build()
        assert view.session is None
        assert _line(_text(view), "session") == "session: -"

    def test_bound_session_pruned(self) -> None:
        seed_queue(
            [make_task(status=QueueItemStatus.BLOCKED_ON_USER, session_id="gone")]
        )
        view = _build()
        assert view.session is not None
        assert view.session.id == "gone"
        assert view.session.status is None
        assert view.last_result is None
        text = _text(view)
        assert _line(text, "session") == "session: gone (session not found)"
        assert _line(text, "details") == "details: - (session not found)"

    def test_attention_state_flows_through(self) -> None:
        self._seed_running(
            status=SessionStatus.ACTIVE,
            liveness_bucket=LivenessBucket.STALE_45M,
            liveness_attention_evidence_key="k",
        )
        view = _build()
        assert view.session is not None
        assert view.session.attention_state == "dead_session_paged"
        assert view.session.liveness_bucket == "stale_45m"
        assert _line(_text(view), "attention") == "attention: dead_session_paged"


class TestDuplicateRows:
    def test_other_rows_and_no_warning(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        old = make_task(priority=1, created_at=_NOW - timedelta(hours=2))
        new = make_task(priority=7, created_at=_NOW - timedelta(hours=1))
        other_client = make_task(client="other")
        seed_queue([old, new, other_client])
        view = _build()
        assert view.priority == 7
        assert view.other_rows == 1
        assert "Warning" not in capsys.readouterr().err


class TestClientResolution:
    def _store(self) -> DevQueueStore:
        return DevQueueStore(
            tasks=[
                make_task(),
                make_task(ticket_id="ACM-2"),
                make_task(ticket_id="ACM-2", client="beta"),
                make_task(ticket_id="ACM-2", client="beta"),
            ]
        )

    def test_find_ticket_clients(self) -> None:
        assert find_ticket_clients(self._store(), "ACM-2") == [_C, "beta"]
        assert find_ticket_clients(self._store(), "nope") == []

    def test_other_row_count_counts_same_client_rows_beyond_the_first(self) -> None:
        store = self._store()
        assert other_row_count(store, _T, _C) == 0
        assert other_row_count(store, "ACM-2", "beta") == 1
        triple = DevQueueStore(tasks=[make_task() for _ in range(3)])
        assert other_row_count(triple, _T, _C) == 2

    def test_next_row_created_at_is_the_next_sibling_row_of_the_same_client(
        self,
    ) -> None:
        early = datetime(2026, 10, 27, 11, tzinfo=UTC)
        mid = datetime(2026, 10, 27, 12, tzinfo=UTC)
        late = datetime(2026, 10, 27, 13, tzinfo=UTC)
        rows = [make_task(created_at=at) for at in (late, early, mid)]
        stranger = make_task(client="beta", created_at=mid)
        other_ticket = make_task(ticket_id="ACM-2", created_at=late)
        store = DevQueueStore(tasks=[*rows, stranger, other_ticket])

        assert cw.ticket_view.next_row_created_at(store, rows[1]) == mid
        assert cw.ticket_view.next_row_created_at(store, rows[2]) == late
        assert cw.ticket_view.next_row_created_at(store, rows[0]) is None
        assert cw.ticket_view.next_row_created_at(store, stranger) is None

    def test_next_row_created_at_skips_rows_created_at_the_same_instant(
        self,
    ) -> None:
        at = datetime(2026, 10, 27, 11, tzinfo=UTC)
        rows = [make_task(created_at=at), make_task(created_at=at)]
        store = DevQueueStore(tasks=rows)

        assert cw.ticket_view.next_row_created_at(store, rows[0]) is None

    def test_other_row_count_ignores_other_clients_and_missing_rows(self) -> None:
        store = self._store()
        assert other_row_count(store, "ACM-2", _C) == 0
        assert other_row_count(store, "nope", _C) == 0

    def test_single_client_auto_selected(self) -> None:
        assert resolve_view_client(self._store(), _T, None) == _C

    def test_override_wins(self) -> None:
        assert resolve_view_client(self._store(), _T, "beta") == "beta"

    def test_unknown_ticket(self) -> None:
        with pytest.raises(CwError, match="No dev-queue task found"):
            resolve_view_client(self._store(), "nope", None)

    def test_ambiguous_ticket(self) -> None:
        with pytest.raises(CwError, match="pass -c") as exc:
            resolve_view_client(self._store(), "ACM-2", None)
        assert _C in str(exc.value)
        assert "beta" in str(exc.value)


class TestClientMissingFromConfig:
    def test_view_still_renders(self) -> None:
        seed_queue([make_task(client="ghost")])
        view = _build(client="ghost")
        assert view.attempt_ceiling == load_orchestrator_config().global_attempt_ceiling
        assert view.dispatch is not None
        assert view.dispatch.lane_paused is None
        assert _line(_text(view), "client") == "client: ghost"


class TestReadOnce:
    def _spy(self, monkeypatch: pytest.MonkeyPatch) -> list[int]:
        calls: list[int] = []
        real = cw.ticket_view.read_events

        def _spy(**kwargs: object) -> list[OrchestratorEvent]:
            calls.append(1)
            return real(**kwargs)

        monkeypatch.setattr("cw.ticket_view.read_events", _spy)
        return calls

    def test_pending_rows_share_one_event_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._spy(monkeypatch)
        ids = ["ACM-1", "ACM-2", "ACM-3"]
        seed_queue([make_task(ticket_id=t) for t in ids])
        sources = ViewSources()
        for ticket in ids:
            build_ticket_view(ticket, _C, now=_NOW, sources=sources)
        assert len(calls) == 1

    def test_terminal_rows_never_read_events(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._spy(monkeypatch)
        seed_queue(
            [
                make_task(status=QueueItemStatus.COMPLETED),
                make_task(ticket_id="ACM-2", status=QueueItemStatus.CANCELLED),
            ]
        )
        sources = ViewSources()
        build_ticket_view(_T, _C, now=_NOW, sources=sources)
        build_ticket_view("ACM-2", _C, now=_NOW, sources=sources)
        assert calls == []


def _event(at: datetime, **payload: object) -> OrchestratorEvent:
    return OrchestratorEvent(
        type=OrchestratorEventType.DISPATCH_TICK,
        payload={"client": _C, **payload},
        created_at=at,
    )


class TestClientTickSnapshots:
    def test_per_ticket_events_do_not_overwrite_client_snapshot(self) -> None:
        client_tick = _event(
            _NOW - timedelta(seconds=20), skip_reason="cap_full", cap=2
        )
        per_ticket = _event(
            _NOW - timedelta(seconds=5), ticket_id=_T, skip_reason="worktree_occupied"
        )
        snapshots = client_tick_snapshots([client_tick, per_ticket])
        assert snapshots[_C].skip_reason == "cap_full"
        assert snapshots[_C].tick_at == client_tick.created_at

    def test_matches_latest_tick_without_per_ticket_events(self) -> None:
        events = [
            _event(_NOW - timedelta(seconds=20), skip_reason="cap_full", cap=2),
            _event(_NOW - timedelta(seconds=5), skip_reason="none", cap=2),
        ]
        assert client_tick_snapshots(events) == _latest_tick_by_client(events)


def _views_for_every_status() -> list[TicketView]:
    tasks = [
        make_task(ticket_id=f"ACM-{index}", status=status)
        for index, status in enumerate(QueueItemStatus)
    ]
    seed_queue(tasks)
    sources = ViewSources()
    return [
        build_ticket_view(t.ticket_id, _C, now=_NOW, sources=sources) for t in tasks
    ]


class TestRenderer:
    def test_key_set_and_order_identical_for_every_status(self) -> None:
        for view in _views_for_every_status():
            text = _text(view)
            keys = [
                ln.split(":", 1)[0]
                for ln in text.splitlines()
                if not ln.startswith(" ")
            ]
            assert keys == _TEXT_KEYS, view.status
            assert "|" not in text

    def test_next_lines_are_indented_cw_commands(self) -> None:
        for view in _views_for_every_status():
            lines = _text(view).splitlines()
            after = lines[lines.index("next:") + 1 :]
            assert after
            assert all(ln.startswith("  cw ") for ln in after)
            assert len(after) == len(view.next)

    def test_blocked_on_pr_is_built_and_rendered(self) -> None:
        """#2321: a dependency hold shows the PR it waits on; others show ``-``."""
        seed_queue(
            [
                make_task(
                    status=QueueItemStatus.BLOCKED_ON_USER,
                    disposition="dependency_hold",
                    blocked_reason="dependency_unmerged",
                    blocked_on_pr=9,
                )
            ]
        )
        view = _build()
        assert view.blocked_on_pr == 9
        assert _line(_text(view), "blocked_on_pr") == "blocked_on_pr: 9"

    def test_cross_repo_blocked_on_pr_is_qualified(self) -> None:
        """#3634: an explicit ref renders ``o/r#9``; --json keeps an int."""
        seed_queue(
            [
                make_task(
                    status=QueueItemStatus.BLOCKED_ON_USER,
                    disposition="dependency_hold",
                    blocked_reason="dependency_unmerged",
                    blocked_on_pr={"repo": "o/r", "number": 9},
                )
            ]
        )
        view = _build()
        assert view.blocked_on_pr == 9
        assert view.blocked_on_repo == "o/r"
        assert _line(_text(view), "blocked_on_pr") == "blocked_on_pr: o/r#9"
        dumped = json.loads(view.model_dump_json())
        assert dumped["blocked_on_pr"] == 9
        assert dumped["blocked_on_repo"] == "o/r"

    def test_same_repo_blocked_on_repo_is_null(self) -> None:
        seed_queue(
            [
                make_task(
                    status=QueueItemStatus.BLOCKED_ON_USER,
                    disposition="dependency_hold",
                    blocked_reason="dependency_unmerged",
                    blocked_on_pr=9,
                )
            ]
        )
        view = _build()
        assert view.blocked_on_repo is None
        assert json.loads(view.model_dump_json())["blocked_on_pr"] == 9

    def test_blocked_on_pr_absent_renders_dash(self) -> None:
        seed_queue([make_task()])
        view = _build()
        assert view.blocked_on_pr is None
        assert _line(_text(view), "blocked_on_pr") == "blocked_on_pr: -"

    def test_first_lines(self) -> None:
        seed_queue([make_task(lane="default", priority=4)])
        text = _text(_build())
        assert text.splitlines()[:4] == [
            f"ticket: {_T}",
            f"client: {_C}",
            "status: pending",
            "stage: plan",
        ]
        assert _line(text, "priority") == "priority: 4"
        assert _line(text, "other_rows") == "other_rows: 0"
        assert _line(text, "disposition") == "disposition: -"

    def test_rearm_owed_marker_is_visible(self) -> None:
        seed_queue(
            [
                make_task(
                    auto_merge_rearm_pr_url=_PR_URL,
                    auto_merge_rearm_owed_at=_NOW,
                )
            ]
        )

        view = _build()

        assert view.auto_merge_rearm_owed_at == _NOW
        assert view.auto_merge_rearm_pr_url == _PR_URL
        assert (
            _line(_text(view), "auto_merge_rearm_pr")
            == f"auto_merge_rearm_pr: {_PR_URL}"
        )
        assert _line(_text(view), "auto_merge_rearm_owed_since") == (
            "auto_merge_rearm_owed_since: 2026-10-15T18:00:00Z"
        )


class TestJsonContract:
    def test_round_trip(self) -> None:
        for view in _views_for_every_status():
            assert TicketView.model_validate_json(view.model_dump_json()) == view
            assert view.schema_version == 1

    def test_field_set_matches_documented_contract(self) -> None:
        assert set(TicketView.model_fields) == _DOCUMENTED_FIELDS

    def test_extra_fields_are_forbidden(self) -> None:
        seed_queue([make_task()])
        payload = _build().model_dump(mode="json")
        payload["surprise"] = 1
        with pytest.raises(ValueError, match="surprise"):
            TicketView.model_validate(payload)


_OVERRIDE_CMD = (
    'cw dev-queue approve ACM-1 -c acme --override-must-fix --reason "<why>"'
)
_SHIP_CMD = "cw dev-queue requeue ACM-1 -c acme --stage finalize"
_SHIP_CAVEAT = (
    "if the ticket or lane has a finalize hold, operator signoff or"
    " scope_hint: large, this step is the human's."
)


def _must_fix_row(*, overridden: bool) -> TicketTask:
    return make_task(
        status=QueueItemStatus.BLOCKED_ON_USER,
        stage=Stage.REVIEW,
        session_id="sess-1",
        blocked_reason=CODEX_MUST_FIX_FINDINGS,
        must_fix_override=(
            MustFixOverride(
                actor="alice",
                reason="fp",
                reviewed_sha="a" * 40,
                finding_ids=[],
                recorded_at=_NOW,
            )
            if overridden
            else None
        ),
    )


def _write_orchestrator_config(text: str) -> None:
    path = orchestrator_config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class TestResolveHumanOptIn:
    """R5 (a''): the config-resolved human opt-in ``show``/``tasks`` pass in."""

    @pytest.mark.parametrize(
        ("task_overrides", "lane_kwargs", "config", "expected"),
        [
            ({"hold_finalize": "manual"}, {}, OrchestratorConfig(), True),
            ({"signoff": "operator"}, {}, OrchestratorConfig(), True),
            ({}, {"finalize_gate": "manual"}, OrchestratorConfig(), True),
            ({}, {"signoff": "operator"}, OrchestratorConfig(), True),
            ({}, {}, OrchestratorConfig(default_finalize_gate="manual"), True),
            ({}, {}, OrchestratorConfig(default_signoff="operator"), True),
            ({}, {}, OrchestratorConfig(), False),
        ],
        ids=[
            "ticket_hold",
            "ticket_signoff",
            "lane_finalize_gate",
            "lane_signoff",
            "global_finalize_gate",
            "global_signoff",
            "nothing_armed",
        ],
    )
    def test_resolution(
        self,
        tmp_path: Path,
        task_overrides: dict[str, object],
        lane_kwargs: dict[str, str],
        config: OrchestratorConfig,
        expected: bool,
    ) -> None:
        write_lane_client(_C, tmp_path / "ws", **lane_kwargs)
        task = make_task(**task_overrides)
        client_cfg = get_effective_client(_C)
        assert resolve_human_opt_in(task, client_cfg, config) is expected

    def test_unconfigured_client_falls_through_to_the_global_default(self) -> None:
        task = make_task()
        armed = OrchestratorConfig(default_finalize_gate="manual")
        assert resolve_human_opt_in(task, None, armed) is True
        assert resolve_human_opt_in(task, None, OrchestratorConfig()) is False

    def test_another_lanes_gate_does_not_apply(self, tmp_path: Path) -> None:
        write_clients_yaml(
            ClientSpec(
                _C,
                tmp_path / "ws",
                lanes=[
                    {"name": DEFAULT_LANE},
                    {"name": "fast", "finalize_gate": "manual"},
                ],
            ),
            ensure_workspaces=True,
        )
        task = make_task(lane=DEFAULT_LANE)
        client_cfg = get_effective_client(_C)
        assert resolve_human_opt_in(task, client_cfg, OrchestratorConfig()) is False


class TestNextCommandsOptIn:
    @pytest.mark.parametrize("overridden", [False, True], ids=["rule6", "rule6a"])
    @pytest.mark.parametrize(
        "arm",
        ["lane_finalize_gate", "lane_signoff", "global_finalize_gate"],
    )
    def test_armed_opt_in_drops_the_finalize_jump(
        self, tmp_path: Path, overridden: bool, arm: str
    ) -> None:
        if arm == "lane_finalize_gate":
            write_lane_client(_C, tmp_path / "ws", finalize_gate="manual")
        elif arm == "lane_signoff":
            write_lane_client(_C, tmp_path / "ws", signoff="operator")
        else:
            _write_orchestrator_config("default_finalize_gate: manual\n")
        seed_queue([_must_fix_row(overridden=overridden)])
        view = _build()
        assert [c.command for c in view.next] == [_OVERRIDE_CMD]
        assert not [c for c in view.next if "--stage finalize" in c.command]
        assert _SHIP_CMD not in _text(view)

    @pytest.mark.parametrize("overridden", [False, True], ids=["rule6", "rule6a"])
    def test_nothing_armed_keeps_the_ship_step_with_its_caveat(
        self, overridden: bool
    ) -> None:
        seed_queue([_must_fix_row(overridden=overridden)])
        view = _build()
        ship = [c for c in view.next if c.command == _SHIP_CMD]
        assert len(ship) == 1
        assert ship[0].purpose.endswith(_SHIP_CAVEAT)
        assert f"  {_SHIP_CMD}   # {ship[0].purpose}" in _text(view)

    @pytest.mark.parametrize("overridden", [False, True], ids=["rule6", "rule6a"])
    def test_lane_without_finalize_lists_a_plain_requeue(
        self, tmp_path: Path, overridden: bool
    ) -> None:
        """#2765: a lane with no finalize stage has no ship step to list."""
        write_lane_client(
            _C,
            tmp_path / "ws",
            lane_stages={DEFAULT_LANE: ("plan", "impl", "review")},
        )
        seed_queue([_must_fix_row(overridden=overridden)])
        view = _build()
        assert [c.command for c in view.next] == ["cw dev-queue requeue ACM-1 -c acme"]
        assert _SHIP_CMD not in _text(view)
        assert "--stage finalize" not in _text(view)


_NO_FINALIZE = ("plan", "impl", "review")
_FACT_ERRORS = [
    CwError("x"),
    OSError("disk"),
    ValueError("bad"),
    yaml.YAMLError("y"),
]


class TestNextCommandFacts:
    """#2765: the caller-resolved facts the lossy channels pass to next_commands."""

    def test_lane_without_finalize(self, tmp_path: Path) -> None:
        write_lane_client(_C, tmp_path / "ws", lane_stages={DEFAULT_LANE: _NO_FINALIZE})
        facts = next_command_facts(_must_fix_row(overridden=False), ViewSources())
        assert facts == NextCommandFacts(False, PipelinePosition.TERMINAL, False)
        assert facts.finalize_in_pipeline is False

    def test_default_lane(self) -> None:
        facts = next_command_facts(_must_fix_row(overridden=False), ViewSources())
        assert facts == NextCommandFacts(False, PipelinePosition.INTERIOR, True)

    def test_unconfigured_client(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _unconfigured(_name: str) -> object:
            msg = "no such client"
            raise CwError(msg)

        monkeypatch.setattr("cw.ticket_view.get_effective_client", _unconfigured)
        facts = next_command_facts(_must_fix_row(overridden=False), ViewSources())
        assert facts == NextCommandFacts(False, PipelinePosition.INTERIOR, True)

    @pytest.mark.parametrize("error", _FACT_ERRORS)
    def test_unreadable_config_falls_back(
        self, error: Exception, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _fail(_self: ViewSources, _name: str) -> object:
            raise error

        monkeypatch.setattr(ViewSources, "effective_client", _fail)
        facts = next_command_facts(_must_fix_row(overridden=False), ViewSources())
        assert facts == NextCommandFacts(True, PipelinePosition.INTERIOR, True)


# --- #2696: the lane pause cause and resume hint ------------------------------

_PAUSED_AT = _NOW - timedelta(minutes=5)


def _breaker_override(**updates: object) -> LaneConcurrencyOverride:
    base = LaneConcurrencyOverride(
        paused=True,
        paused_at=_PAUSED_AT,
        pause_source="circuit_breaker",
        pause_trigger="spawn_errors",
        consecutive_spawn_errors=3,
        recent_spawn_errors=["boom"],
        circuit_trip_streak=1,
        circuit_auto_resume_at=_PAUSED_AT + timedelta(minutes=15),
    )
    return base.model_copy(update=updates)


def _skip_reason_block(view: TicketView) -> list[str]:
    lines = _text(view).splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("skip_reason:"))
    end = next(i for i in range(start + 1, len(lines)) if not lines[i].startswith(" "))
    return lines[start:end]


class TestLanePause:
    @pytest.mark.parametrize(
        ("trigger", "wording"),
        [
            ("spawn_errors", "spawn errors"),
            ("worktree_errors", "worktree setup errors"),
        ],
    )
    def test_circuit_breaker_pause_lines_follow_the_skip_reason(
        self, trigger: str, wording: str
    ) -> None:
        write_lane_override(
            _C, "default", override=_breaker_override(pause_trigger=trigger)
        )
        seed_queue([make_task()])

        view = _build()

        assert view.dispatch is not None
        assert view.dispatch.lane_pause is not None
        assert view.dispatch.lane_pause.source == "circuit_breaker"
        assert view.dispatch.lane_pause.trigger == trigger
        assert _skip_reason_block(view) == [
            "skip_reason: lane_circuit_paused"
            " (source=row, lane paused by its circuit breaker)",
            "  paused since 2026-10-15T17:55:00Z (5m ago) by circuit_breaker"
            f" ({wording}, trip #1)",
            "    last spawn errors (oldest first):",
            "      - boom",
            "    auto-resume: 2026-10-15T18:10:00Z (in 10m)",
            "    resume: cw lane resume acme default",
        ]

    def test_operator_pause_without_tick_data(self) -> None:
        write_lane_override(
            _C,
            "default",
            override=LaneConcurrencyOverride(
                paused=True, paused_at=_PAUSED_AT, pause_source="operator"
            ),
        )
        seed_queue([make_task()])

        view = _build()

        assert _skip_reason_block(view) == [
            "skip_reason: - [lane paused]",
            "  paused since 2026-10-15T17:55:00Z (5m ago) by operator",
            "    auto-resume: no (operator-held)",
            "    resume: cw lane resume acme default",
        ]

    def test_declared_pause(self, tmp_path: Path) -> None:
        write_lane_client(_C, tmp_path / "ws", paused=True)
        seed_queue([make_task()])

        view = _build()

        assert view.dispatch is not None
        assert view.dispatch.lane_pause is not None
        assert view.dispatch.lane_pause.source == "declared"
        assert _skip_reason_block(view)[1] == "  paused: declared in clients.yaml"

    def test_unpaused_lane_has_no_lane_pause(self) -> None:
        seed_queue([make_task()])

        view = _build()

        assert view.dispatch is not None
        assert view.dispatch.lane_pause is None
        assert _skip_reason_block(view) == ["skip_reason: -"]

    def test_non_pending_row_has_no_dispatch(self) -> None:
        write_lane_override(_C, "default", override=_breaker_override())
        seed_queue([make_task(status=QueueItemStatus.RUNNING)])

        assert _build().dispatch is None

    def test_worktree_tripped_lane_reports_lane_circuit_paused(self) -> None:
        write_lane_override(
            _C,
            "default",
            override=LaneConcurrencyOverride(
                paused=True, consecutive_worktree_errors=9
            ),
        )
        seed_queue([make_task()])

        view = _build()

        assert view.dispatch is not None
        assert view.dispatch.skip_reason == "lane_circuit_paused"

    def test_disabled_auto_resume_is_reported(self) -> None:
        _write_orchestrator_config("lane_circuit_auto_resume_minutes: 0\n")
        write_lane_override(_C, "default", override=_breaker_override())
        seed_queue([make_task()])

        view = _build()

        assert view.dispatch is not None
        assert view.dispatch.lane_pause is not None
        assert view.dispatch.lane_pause.auto_resume_enabled is False
        assert (
            "    auto-resume: off (lane_circuit_auto_resume_minutes=0)"
            in _skip_reason_block(view)
        )


class TestFixAgent:
    """#3963: `show` names the fix agent a held RUNNING row is waiting on."""

    @staticmethod
    def _fix_session() -> Session:
        from cw.models import SessionStatus
        from tests._shared.session_seeding import _make_daemon_session

        return _make_daemon_session(
            id="fix-1",
            name=f"{_C}/fix/{_T}",
            client=_C,
            status=SessionStatus.ACTIVE,
            surface_ref=_SURFACE,
        )

    def test_held_row_names_the_fix_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        patch_roster(monkeypatch, {_SURFACE})
        review = make_task(
            status=QueueItemStatus.RUNNING,
            session_id="rev-1",
            fix_dispatch_session_id="fix-1",
        )
        review_session = bound_session_for(review, surface_ref=_SURFACE)
        seed_queue([review], [review_session, self._fix_session()])

        view = _build()

        assert view.fix_agent is not None
        assert view.fix_agent.pending_dispatch is False
        assert view.fix_agent.session is not None
        assert view.fix_agent.session.id == "fix-1"
        assert view.fix_agent.session.status == "active"
        assert view.fix_agent.session.in_roster is True
        fix_lines = [
            ln for ln in _text(view).splitlines() if ln.startswith("fix_agent:")
        ]
        assert len(fix_lines) == 1
        assert "fix-1" in fix_lines[0]

    def test_pending_dispatch_has_no_session(self) -> None:
        from cw.models.tasks.records import PendingFixDispatch

        pending = PendingFixDispatch(
            prompt="p",
            label="review",
            cycle=1,
            requested_by_session_id="rev-1",
            requested_at=_NOW,
        )
        task = make_task(
            status=QueueItemStatus.RUNNING,
            session_id="rev-1",
            pending_fix_dispatch=pending,
        )
        seed_queue([task], [bound_session_for(task, surface_ref=_SURFACE)])

        view = _build()

        assert view.fix_agent is not None
        assert view.fix_agent.pending_dispatch is True
        assert view.fix_agent.session is None
        assert _line(_text(view), "fix_agent") == (
            "fix_agent: dispatch pending (no fix session yet)"
        )

    def test_fix_session_missing_from_state_is_named_not_found(self) -> None:
        task = make_task(
            status=QueueItemStatus.RUNNING,
            session_id="rev-1",
            fix_dispatch_session_id="fix-gone",
        )
        seed_queue([task], [bound_session_for(task, surface_ref=_SURFACE)])

        view = _build()

        assert view.fix_agent is not None
        assert view.fix_agent.session is not None
        assert view.fix_agent.session.id == "fix-gone"
        assert view.fix_agent.session.status is None

    def test_held_row_still_renders_its_stored_advisory_note(self) -> None:
        """Read-time rendering is unchanged: the stored note is shown (#3982)."""
        task = make_task(
            status=QueueItemStatus.RUNNING,
            session_id="rev-1",
            fix_dispatch_session_id="fix-gone",
            advisory_note="?session_mismatch",
        )
        seed_queue([task], [bound_session_for(task, surface_ref=_SURFACE)])

        view = _build()

        assert view.advisory_note == "?session_mismatch"
        assert _line(_text(view), "reason") == "reason: ?session_mismatch (advisory)"

    def test_unheld_row_has_no_fix_agent(self) -> None:
        task = make_task(status=QueueItemStatus.RUNNING, session_id="rev-1")
        seed_queue([task], [bound_session_for(task, surface_ref=_SURFACE)])

        view = _build()

        assert view.fix_agent is None
        assert _line(_text(view), "fix_agent") == "fix_agent: -"
