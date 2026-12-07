"""Tests for the fix-dispatch view on ``cw dev-queue show`` (#4034)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from cw.models import CwState, SessionPurpose
from cw.models.enums import QueueItemStatus
from cw.models.ticket_view import FixDispatchView, SessionView, TicketView
from cw.ticket_view import (
    ViewSources,
    _session_text,
    build_ticket_view,
    render_ticket_view,
)
from cw.ticket_view_fix import build_fix_dispatch_view, fix_dispatch_text
from tests._reconcile_helpers import _make_pending_fix_dispatch
from tests._shared.session_seeding import _make_daemon_session
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    install_acme_client,
    make_task,
    patch_roster,
    seed_queue,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import Session, TicketTask

_NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
_REQUESTED_AT = datetime(2026, 12, 6, 9, 30, 15, tzinfo=UTC)
_REQUESTED_TEXT = "2026-12-06T09:30:15Z"
_FIX_ID = "fix-sess"
_SURFACE = "abcdef12"


@pytest.fixture(autouse=True)
def _acme(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_acme_client(tmp_path, monkeypatch)


def _fix_session(**overrides: object) -> Session:
    kwargs: dict[str, object] = {
        "id": _FIX_ID,
        "name": f"{ACME}/fix/{ACME_TICKET}",
        "client": ACME,
        "purpose": SessionPurpose.FIX,
        "surface_ref": _SURFACE,
    }
    kwargs.update(overrides)
    return _make_daemon_session(**kwargs)


def _running_row(**overrides: object) -> TicketTask:
    kwargs: dict[str, object] = {
        "status": QueueItemStatus.RUNNING,
        "session_id": "review-sess",
        "fix_dispatch_session_id": _FIX_ID,
    }
    kwargs.update(overrides)
    return make_task(**kwargs)


def _build() -> TicketView:
    return build_ticket_view(ACME_TICKET, ACME, now=_NOW, sources=ViewSources())


def _fix_line(view: TicketView) -> str:
    text = render_ticket_view(view, now=_NOW)
    lines = [ln for ln in text.splitlines() if ln.startswith("fix_dispatch:")]
    assert len(lines) == 1, lines
    return lines[0]


class TestBuildFixDispatchView:
    def test_none_when_row_has_neither(self) -> None:
        assert build_fix_dispatch_view(make_task(), CwState(), ViewSources()) is None

    def test_bound_session_is_resolved(self, monkeypatch: pytest.MonkeyPatch) -> None:
        patch_roster(monkeypatch, {_SURFACE})
        seed_queue([_running_row()], [_fix_session()])

        view = _build()

        assert view.fix_dispatch is not None
        assert view.fix_dispatch.session_id == _FIX_ID
        assert view.fix_dispatch.session == SessionView(
            id=_FIX_ID,
            status="active",
            liveness_bucket="live",
            in_roster=True,
            attention_state=None,
        )
        assert view.fix_dispatch.pending_cycle is None
        assert view.fix_dispatch.pending_requested_at is None
        assert _fix_line(view) == (
            f"fix_dispatch: {_FIX_ID} (active, liveness=live, in_roster=yes)"
        )

    def test_session_missing_from_roster_reads_in_roster_no(self) -> None:
        seed_queue([_running_row()], [_fix_session()])

        view = _build()

        assert view.fix_dispatch is not None
        assert view.fix_dispatch.session is not None
        assert view.fix_dispatch.session.in_roster is False
        assert "in_roster=no" in _fix_line(view)

    def test_unreadable_roster_reads_in_roster_unknown(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        patch_roster(monkeypatch, None)
        seed_queue([_running_row()], [_fix_session()])

        view = _build()

        assert view.fix_dispatch is not None
        assert view.fix_dispatch.session is not None
        assert view.fix_dispatch.session.in_roster is None
        assert "in_roster=unknown" in _fix_line(view)

    def test_unresolvable_session_id_reads_not_found(self) -> None:
        seed_queue([_running_row(fix_dispatch_session_id="gone-sess")])

        view = _build()

        assert view.fix_dispatch is not None
        assert view.fix_dispatch.session_id == "gone-sess"
        assert view.fix_dispatch.session is not None
        assert view.fix_dispatch.session.status is None
        assert view.fix_dispatch.session.in_roster is None
        assert _fix_line(view) == "fix_dispatch: gone-sess (session not found)"

    def test_pending_only_row_carries_cycle_and_requested_at(self) -> None:
        pending = _make_pending_fix_dispatch(cycle=3, requested_at=_REQUESTED_AT)
        seed_queue(
            [_running_row(fix_dispatch_session_id=None, pending_fix_dispatch=pending)]
        )

        view = _build()

        assert view.fix_dispatch == FixDispatchView(
            session_id=None,
            session=None,
            pending_cycle=3,
            pending_requested_at=_REQUESTED_AT,
        )
        assert _fix_line(view) == (
            f"fix_dispatch: handoff pending dispatch (cycle 3, since {_REQUESTED_TEXT})"
        )

    def test_row_with_neither_reads_absent_and_json_null(self) -> None:
        seed_queue([make_task()])

        view = _build()

        assert view.fix_dispatch is None
        assert _fix_line(view) == "fix_dispatch: -"
        assert view.model_dump(mode="json")["fix_dispatch"] is None


class TestRosterLaziness:
    def test_roster_not_read_for_row_without_fix_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = patch_roster(monkeypatch, {_SURFACE})
        reads: list[str] = []

        def _spy() -> set[str]:
            reads.append("read")
            return {_SURFACE}

        monkeypatch.setattr(fake, "list_live_session_short_ids_fail_closed", _spy)
        pending = _make_pending_fix_dispatch()
        seed_queue(
            [_running_row(fix_dispatch_session_id=None, pending_fix_dispatch=pending)]
        )

        view = _build()

        assert view.fix_dispatch is not None
        assert reads == []

    def test_roster_not_read_when_fix_session_unresolvable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = patch_roster(monkeypatch, {_SURFACE})
        reads: list[str] = []

        def _spy() -> set[str]:
            reads.append("read")
            return {_SURFACE}

        monkeypatch.setattr(fake, "list_live_session_short_ids_fail_closed", _spy)
        seed_queue([_running_row(fix_dispatch_session_id="gone-sess")])

        view = _build()

        assert view.fix_dispatch is not None
        assert reads == []

    def test_roster_read_for_a_bound_fix_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = patch_roster(monkeypatch, {_SURFACE})
        reads: list[str] = []

        def _spy() -> set[str]:
            reads.append("read")
            return {_SURFACE}

        monkeypatch.setattr(fake, "list_live_session_short_ids_fail_closed", _spy)
        seed_queue([_running_row()], [_fix_session()])

        build_ticket_view(ACME_TICKET, ACME, now=_NOW, sources=ViewSources())

        assert reads == ["read"]


class TestFixDispatchText:
    def test_none_is_absent(self) -> None:
        assert fix_dispatch_text(None, _session_text) == "-"

    def test_view_with_no_session_and_no_pending_is_absent(self) -> None:
        view = FixDispatchView(
            session_id=None,
            session=None,
            pending_cycle=None,
            pending_requested_at=None,
        )
        assert fix_dispatch_text(view, lambda _s: "UNUSED") == "-"

    def test_bound_session_uses_the_injected_session_text(self) -> None:
        session = SessionView(
            id="x1",
            status="active",
            liveness_bucket="live",
            in_roster=True,
            attention_state=None,
        )
        view = FixDispatchView(
            session_id="x1",
            session=session,
            pending_cycle=None,
            pending_requested_at=None,
        )
        assert fix_dispatch_text(view, lambda _s: "INJECTED") == "INJECTED"

    def test_pending_text_when_no_session(self) -> None:
        view = FixDispatchView(
            session_id=None,
            session=None,
            pending_cycle=2,
            pending_requested_at=_REQUESTED_AT,
        )
        assert fix_dispatch_text(view, lambda _s: "UNUSED") == (
            f"handoff pending dispatch (cycle 2, since {_REQUESTED_TEXT})"
        )


class TestSharedSessionBuilder:
    """The row's own session view and the fix session view share one builder (#4034)."""

    def test_row_and_fix_paths_yield_same_view_for_same_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw import ticket_view as tv

        monkeypatch.setattr(tv, "session_attention_state", lambda _task, _sess: None)
        patch_roster(monkeypatch, {_SURFACE})
        session = _fix_session()
        task = _running_row(session_id=_FIX_ID)
        state = CwState(sessions=[session])
        sources = ViewSources()

        fix_view = build_fix_dispatch_view(task, state, sources)

        assert fix_view is not None
        assert fix_view.session is not None
        assert tv._session_view(task, session, sources) == fix_view.session
