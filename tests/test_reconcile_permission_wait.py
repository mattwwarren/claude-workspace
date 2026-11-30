"""Tests for the permission-wait page sweep (#3957).

The roster fixture is reported-shape: its keys are the ones observed on
``claude agents --json`` entries plus the reported ``status: waiting``,
``waitingFor: permission prompt``, ``state: blocked`` and ``tempo: blocked``.
No real waiting capture exists yet (see the PR residual), so nothing else is
invented here.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from cw import native_daemon
from cw.attention_watch import Latch
from cw.config import load_state
from cw.cw_operator_events import _admits
from cw.events import read_events
from cw.models import (
    CwState,
    OperatorChannelForward,
    OrchestratorEventType,
    Session,
    SessionOrigin,
    SessionPurpose,
    SessionStatus,
)
from cw.reconcile import _deps
from cw.reconcile import permission_wait as pw
from cw.reconcile.dirty_checks import normalize_roster
from tests._shared.claude_home_files import write_job_state
from tests._shared.session_seeding import (
    _make_daemon_session,
    _make_ticket_task,
    _seed_sessions,
)

_FIXTURES = Path(__file__).parent / "fixtures"
_SHORT = "abcdef12"
_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
_WAITING_FIXTURE = _FIXTURES / "claude_agents_waiting_permission.json"
_NEEDS_FIXTURE = _FIXTURES / "claude_job_state_blocked_needs.json"


def _waiting_agent(**overrides: object) -> dict[str, object]:
    """Load the reported-shape waiting entry and apply overrides."""
    entry: dict[str, Any] = json.loads(_WAITING_FIXTURE.read_text(encoding="utf-8"))[0]
    entry.update(overrides)
    return entry


@pytest.fixture
def jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the supervisor job-state reader at a temporary jobs directory."""
    base = tmp_path / "jobs"
    base.mkdir()
    monkeypatch.setattr(native_daemon, "_JOBS_PATH", base)
    write_job_state(
        base, _SHORT, json.loads(_NEEDS_FIXTURE.read_text(encoding="utf-8"))
    )
    return base


def _fix_session(**overrides: object) -> Session:
    values: dict[str, object] = {
        "id": "fix-sess",
        "name": "client-a/fix-T-1",
        "client": "client-a",
        "purpose": SessionPurpose.FIX,
        "status": SessionStatus.ACTIVE,
        "surface_ref": _SHORT,
    }
    values.update(overrides)
    return _make_daemon_session(**values)


def _sweep(
    session: Session,
    *,
    agents: list[dict[str, object]] | None = None,
    tasks: list[Any] | None = None,
    now: datetime = _NOW,
) -> list[str]:
    return _sweep_state(
        CwState(sessions=[session]),
        agents=agents,
        tasks=tasks,
        now=now,
    )


def _sweep_state(
    state: CwState,
    *,
    agents: list[dict[str, object]] | None = None,
    tasks: list[Any] | None = None,
    now: datetime = _NOW,
) -> list[str]:
    roster = [_waiting_agent()] if agents is None else agents
    _live, surface_to_full = normalize_roster(roster)
    return pw.sweep_permission_waiting_sessions(
        state,
        agents=roster,
        surface_to_full=surface_to_full,
        tasks=[] if tasks is None else tasks,
        now=now,
    )


def _push_mock() -> MagicMock:
    """The autouse push mock that replaces ``_deps.fire_push_notification``."""
    return cast("MagicMock", _deps.fire_push_notification)


def _pages() -> list[Any]:
    return [
        e
        for e in read_events()
        if e.type == OrchestratorEventType.SESSION_NEEDS_ATTENTION
        and e.payload.get("paused_status") == pw.PERMISSION_PROMPT_BLOCKED_REASON
    ]


class TestPermissionWaitPage:
    def test_pages_a_waiting_fix_session_once_joined_by_fix_dispatch_id(
        self, jobs: Path
    ) -> None:
        session = _fix_session()
        row = _make_ticket_task(
            ticket_id="T-1",
            client="client-a",
            session_id="review-sess",
            fix_dispatch_session_id="fix-sess",
        )
        paged = _sweep(session, tasks=[row])
        assert paged == ["fix-sess"]
        assert session.permission_wait_paged_needs == "approve Entering worktree"
        assert len(_pages()) == 1

    def test_payload_has_canonical_keys_and_row_correlation(self, jobs: Path) -> None:
        row = _make_ticket_task(
            ticket_id="T-1",
            client="client-a",
            session_id="review-sess",
            fix_dispatch_session_id="fix-sess",
            lane="row-lane",
        )
        session = _fix_session(lane="session-lane", claude_session_id="claude-uuid")
        _sweep(session, tasks=[row])
        event = _pages()[0]
        assert set(event.payload) == {
            "session_id",
            "session_name",
            "client",
            "ticket_id",
            "claude_session_id",
            "paused_status",
            "breadcrumbs",
            "crashed",
            "lane",
            "renotify_marker",
            "stage",
        }
        assert event.payload["ticket_id"] == "T-1"
        assert event.payload["lane"] == "row-lane"
        assert event.payload["session_id"] == "fix-sess"
        assert event.payload["session_name"] == "client-a/fix-T-1"
        assert event.payload["client"] == "client-a"
        assert event.payload["claude_session_id"] == "claude-uuid"
        assert event.payload["crashed"] is False
        assert event.payload["renotify_marker"] == f"{_NOW.isoformat()}|fix-sess"
        assert event.payload["stage"] == row.stage.value
        assert event.correlation_id == "T-1"
        assert "claude attach abcdef12" in str(event.payload["breadcrumbs"])
        assert "cw spawn close fix-sess" in str(event.payload["breadcrumbs"])

    def test_stage_worker_joined_by_session_id_pages(self, jobs: Path) -> None:
        # Ticket and lane differ from what the session alone would give, so the
        # payload proves the row was joined.
        row = _make_ticket_task(
            ticket_id="T-7",
            client="client-a",
            session_id="stage-sess",
            lane="row-lane",
        )
        session = _make_daemon_session(
            id="stage-sess",
            name="client-a/auto-dev/T-2",
            surface_ref=_SHORT,
            lane="session-lane",
        )
        assert _sweep(session, tasks=[row]) == ["stage-sess"]
        payload = _pages()[0].payload
        assert payload["ticket_id"] == "T-7"
        assert payload["stage"] == row.stage.value
        assert payload["lane"] == "row-lane"

    def test_no_row_falls_back_to_ticket_from_session_name(self, jobs: Path) -> None:
        _sweep(
            _make_daemon_session(
                id="auto-sess",
                name="client-a/auto-dev/T-1",
                surface_ref=_SHORT,
                lane="session-lane",
            )
        )
        event = _pages()[0]
        assert event.payload["ticket_id"] == "T-1"
        assert event.payload["lane"] == "session-lane"
        assert "stage" not in event.payload
        assert event.correlation_id == "T-1"

    def test_fix_session_without_row_has_no_ticket(self, jobs: Path) -> None:
        # ticket_id_for_session returns None for fix-<ticket> names (#3957 finding).
        _sweep(_fix_session())
        assert _pages()[0].payload["ticket_id"] is None

    def test_no_row_and_no_ticket_name_uses_session_id_for_correlation(
        self, jobs: Path
    ) -> None:
        _sweep(_fix_session(name="client-a/scratch"))
        event = _pages()[0]
        assert event.payload["ticket_id"] is None
        assert event.correlation_id == "fix-sess"

    def test_another_clients_row_is_not_joined(self, jobs: Path) -> None:
        other = _make_ticket_task(
            ticket_id="T-9",
            client="client-b",
            session_id="review-sess",
            fix_dispatch_session_id="fix-sess",
        )
        _sweep(_fix_session(name="client-a/scratch"), tasks=[other])
        event = _pages()[0]
        assert event.payload["ticket_id"] is None
        assert "stage" not in event.payload

    def test_any_tool_request_pages(self, jobs: Path) -> None:
        write_job_state(jobs, _SHORT, {"needs": "approve Bash(rm -rf build)"})
        assert _sweep(_fix_session()) == ["fix-sess"]
        assert "approve Bash" in str(_pages()[0].payload["breadcrumbs"])

    @pytest.mark.parametrize(
        "entry_overrides",
        [
            {"status": "busy", "waitingFor": None},
            {"status": "idle", "waitingFor": None},
            {"waitingFor": "tool approval"},
        ],
    )
    def test_no_page_when_not_a_permission_wait(
        self, jobs: Path, entry_overrides: dict[str, object]
    ) -> None:
        assert _sweep(_fix_session(), agents=[_waiting_agent(**entry_overrides)]) == []
        assert _pages() == []

    @pytest.mark.parametrize(
        "session_overrides",
        [
            {"origin": SessionOrigin.USER},
            {"is_orchestrator": True},
            {"purpose": SessionPurpose.ORCHESTRATE},
            {"status": SessionStatus.COMPLETED},
            {"surface_ref": None},
        ],
    )
    def test_no_page_for_ineligible_sessions(
        self, jobs: Path, session_overrides: dict[str, object]
    ) -> None:
        assert _sweep(_fix_session(**session_overrides)) == []
        assert _pages() == []

    def test_page_is_forwarded_by_the_default_operator_channel(
        self, jobs: Path
    ) -> None:
        _sweep(_fix_session())
        assert _admits(_pages()[0], OperatorChannelForward())

    def test_session_absent_from_roster_pages_nothing(self, jobs: Path) -> None:
        assert _sweep(_fix_session(), agents=[]) == []
        assert _pages() == []


class TestPermissionWaitWatchDelivery:
    def test_watch_latch_admits_two_sessions_sharing_a_slot(self, jobs: Path) -> None:
        # Same client, same lane, no ticket: one latch key for both (#4032).
        other_short = "fedcba98"
        write_job_state(
            jobs, other_short, json.loads(_NEEDS_FIXTURE.read_text(encoding="utf-8"))
        )
        state = CwState(
            sessions=[
                _fix_session(id="sess-a", name="client-a/scratch-a", lane="debt"),
                _fix_session(
                    id="sess-b",
                    name="client-a/scratch-b",
                    lane="debt",
                    surface_ref=other_short,
                ),
            ]
        )
        agents = [
            _waiting_agent(),
            _waiting_agent(
                id=other_short, sessionId="fedcba98-3456-4789-8abc-def012345678"
            ),
        ]
        assert _sweep_state(state, agents=agents) == ["sess-a", "sess-b"]

        latch = Latch()
        assert [latch.admit(page) for page in _pages()] == [True, True]


class TestPermissionWaitDedupe:
    def test_same_request_is_silent_and_changed_request_pages_again(
        self, jobs: Path
    ) -> None:
        session = _fix_session()
        _sweep(session)
        assert _sweep(session) == []
        write_job_state(jobs, _SHORT, {"needs": "approve Bash(make test)"})
        later = _NOW + timedelta(minutes=5)
        assert _sweep(session, now=later) == ["fix-sess"]
        assert [page.payload["renotify_marker"] for page in _pages()] == [
            f"{_NOW.isoformat()}|fix-sess",
            f"{later.isoformat()}|fix-sess",
        ]

    def test_unreadable_needs_stores_placeholder_and_stays_silent(
        self, jobs: Path
    ) -> None:
        (jobs / _SHORT / "state.json").unlink()
        session = _fix_session()
        assert _sweep(session) == ["fix-sess"]
        assert session.permission_wait_paged_needs == pw._UNREPORTED_REQUEST
        assert _sweep(session) == []

    def test_readable_request_after_unreadable_pages_once_more(
        self, jobs: Path
    ) -> None:
        (jobs / _SHORT / "state.json").unlink()
        session = _fix_session()
        _sweep(session)
        write_job_state(jobs, _SHORT, {"needs": "approve Bash(ls)"})
        assert _sweep(session) == ["fix-sess"]
        assert session.permission_wait_paged_needs == "approve Bash(ls)"

    def test_unreadable_after_named_page_is_silent(self, jobs: Path) -> None:
        session = _fix_session()
        _sweep(session)
        (jobs / _SHORT / "state.json").unlink()
        assert _sweep(session) == []
        assert session.permission_wait_paged_needs == "approve Entering worktree"

    def test_unblock_clears_latch_and_a_later_block_pages_again(
        self, jobs: Path
    ) -> None:
        session = _fix_session()
        _sweep(session)
        _sweep(session, agents=[_waiting_agent(status="busy", waitingFor=None)])
        assert session.permission_wait_paged_needs is None
        assert _sweep(session) == ["fix-sess"]

    def test_different_waiting_for_clears_latch(self, jobs: Path) -> None:
        session = _fix_session()
        _sweep(session)
        _sweep(session, agents=[_waiting_agent(waitingFor="tool approval")])
        assert session.permission_wait_paged_needs is None

    def test_absence_from_roster_keeps_latch(self, jobs: Path) -> None:
        session = _fix_session()
        _sweep(session)
        _sweep(session, agents=[])
        assert session.permission_wait_paged_needs == "approve Entering worktree"


class TestPermissionWaitLatchPersistence:
    """The latch must survive a reload, or every tick pages again."""

    def test_page_latch_is_saved_and_silences_the_next_tick(self, jobs: Path) -> None:
        _seed_sessions(_fix_session())

        assert _sweep_state(load_state()) == ["fix-sess"]

        reloaded = load_state()
        latch = reloaded.sessions[0].permission_wait_paged_needs
        assert latch == "approve Entering worktree"
        assert _sweep_state(reloaded) == []
        assert len(_pages()) == 1

    def test_unblock_clears_the_saved_latch(self, jobs: Path) -> None:
        _seed_sessions(
            _fix_session(permission_wait_paged_needs="approve Entering worktree")
        )

        _sweep_state(
            load_state(), agents=[_waiting_agent(status="busy", waitingFor=None)]
        )

        assert load_state().sessions[0].permission_wait_paged_needs is None


class TestPermissionWaitFailureAndRedaction:
    def test_event_write_oserror_leaves_session_unstamped_and_pushes_nothing(
        self, jobs: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reason = "inbox unavailable"

        def _fail(*_args: object, **_kwargs: object) -> None:
            raise OSError(reason)

        monkeypatch.setattr(pw, "record_event", _fail)
        session = _fix_session()
        assert _sweep(session) == []
        assert session.permission_wait_paged_needs is None
        _push_mock().assert_not_called()

    def test_push_fires_once_per_page(self, jobs: Path) -> None:
        _sweep(_fix_session())
        _push_mock().assert_called_once_with("client-a/fix-T-1", "client-a")

    def test_secret_in_the_request_is_redacted_from_page_and_latch(
        self, jobs: Path
    ) -> None:
        # Short enough that truncation alone would keep the whole token.
        token = "ghp_" + "a" * 36
        write_job_state(jobs, _SHORT, {"needs": f"approve {token}"})
        session = _fix_session()

        _sweep(session)

        latch = session.permission_wait_paged_needs
        assert latch is not None
        assert latch.startswith("approve ")
        assert token not in latch
        assert token not in str(_pages()[0].payload["breadcrumbs"])

    def test_long_request_is_cut_at_the_snippet_limit(self, jobs: Path) -> None:
        long_request = "approve Bash(" + "x" * 200 + ")"
        write_job_state(jobs, _SHORT, {"needs": long_request})
        session = _fix_session()

        _sweep(session)

        latch = session.permission_wait_paged_needs
        assert latch is not None
        # 80 characters of the request plus the ellipsis.
        assert len(latch) == 81
        assert latch == long_request[:80] + "…"
        assert long_request not in str(_pages()[0].payload["breadcrumbs"])

    def test_session_status_and_rows_are_unchanged(self, jobs: Path) -> None:
        session = _fix_session()
        row = _make_ticket_task(
            ticket_id="T-1",
            client="client-a",
            session_id="review-sess",
            fix_dispatch_session_id="fix-sess",
        )
        latch_field = {"permission_wait_paged_needs"}
        row_before = row.model_dump()
        session_before = session.model_dump(exclude=latch_field)
        assert _sweep(session, tasks=[row]) == ["fix-sess"]
        assert row.model_dump() == row_before
        assert session.model_dump(exclude=latch_field) == session_before
