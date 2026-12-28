"""Tests for the shared evidence-completion act (#4597, extracted from #4034)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

from cw.events import read_events
from cw.models import (
    CompletionReason,
    CwState,
    OrchestratorEventType,
    SessionStatus,
)
from cw.reconcile import evidenced_completion as ec
from cw.reconcile.deferred import DeferredReconcileJobs, is_surface_stop_queued
from tests._shared.session_seeding import _make_daemon_session

_NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
_FIRST_REF = "abcdef12"
_SECOND_REF = "abcdef34"
_REASON = "a_reason"


def _completions() -> list[ec.EvidencedCompletion]:
    return [
        ec.EvidencedCompletion(
            _make_daemon_session(id="s-1", surface_ref=_FIRST_REF), "T-1", _FIRST_REF
        ),
        ec.EvidencedCompletion(
            _make_daemon_session(id="s-2", surface_ref=_SECOND_REF), "T-2", _SECOND_REF
        ),
    ]


def _complete(
    completions: list[ec.EvidencedCompletion], deferred: DeferredReconcileJobs
) -> list[str]:
    return ec.complete_on_evidence(
        CwState(sessions=[c.session for c in completions]),
        completions,
        reason=_REASON,
        now=_NOW,
        deferred=deferred,
    )


def test_records_marks_and_queues_every_completion() -> None:
    completions = _completions()
    deferred = DeferredReconcileJobs()

    assert _complete(completions, deferred) == ["s-1", "s-2"]

    for completion in completions:
        assert completion.session.status is SessionStatus.COMPLETED
        assert completion.session.completed_reason is CompletionReason.NORMAL
        assert completion.session.completed_at == _NOW
        assert is_surface_stop_queued(deferred, completion.surface_ref)
    events = [
        e for e in read_events() if e.type == OrchestratorEventType.SESSION_COMPLETED
    ]
    assert [e.payload["ticket_id"] for e in events] == ["T-1", "T-2"]
    assert events[0].payload == {
        "session_id": "s-1",
        "session_name": "client-a/auto-dev/T-1",
        "client": "client-a",
        "ticket_id": "T-1",
        "claude_session_id": None,
        "crashed": False,
        "reason": _REASON,
    }


def test_every_event_is_recorded_before_the_single_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    monkeypatch.setattr(ec, "record_event", lambda *_a, **_k: order.append("event"))
    monkeypatch.setattr(ec, "save_state", lambda _s: order.append("save"))

    _complete(_completions(), DeferredReconcileJobs())

    assert order == ["event", "event", "save"]


def test_named_emit_failure_still_completes_and_logs_the_type_only(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _boom(*_a: object, **_k: object) -> None:
        message = "inbox full"
        raise OSError(message)

    monkeypatch.setattr(ec, "record_event", _boom)
    completions = _completions()[:1]
    deferred = DeferredReconcileJobs()
    caplog.set_level(logging.WARNING, logger=ec.__name__)

    assert _complete(completions, deferred) == ["s-1"]

    assert completions[0].session.status is SessionStatus.COMPLETED
    assert is_surface_stop_queued(deferred, _FIRST_REF)
    [record] = caplog.records
    assert f"reason={_REASON} error=OSError" in record.getMessage()
    assert "inbox full" not in caplog.text


def test_unnamed_emit_failure_leaves_state_untouched_but_keeps_earlier_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def _second_raises(_type: object, payload: dict[str, object]) -> None:
        calls.append(str(payload["session_id"]))
        if payload["session_id"] == "s-2":
            message = "unexpected"
            raise RuntimeError(message)

    saves: list[CwState] = []
    monkeypatch.setattr(ec, "record_event", _second_raises)
    monkeypatch.setattr(ec, "save_state", saves.append)
    completions = _completions()
    deferred = DeferredReconcileJobs()

    with pytest.raises(RuntimeError, match="unexpected"):
        _complete(completions, deferred)

    assert calls == ["s-1", "s-2"]
    assert saves == []
    assert {c.session.status for c in completions} == {SessionStatus.ACTIVE}
    assert is_surface_stop_queued(deferred, _FIRST_REF)
    assert not is_surface_stop_queued(deferred, _SECOND_REF)


def test_empty_input_saves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    saves: list[CwState] = []
    monkeypatch.setattr(ec, "save_state", saves.append)
    deferred = DeferredReconcileJobs()

    assert _complete([], deferred) == []

    assert saves == []
    assert deferred.post_lock == []
