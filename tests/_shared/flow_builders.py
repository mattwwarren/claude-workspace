"""Builders for the ``cw usage-report --flow`` tests (#4244).

Sessions with a ``last_result``, the event types the flow fold reads, dated
event-archive files (``_archive``, moved from
``tests/test_event_archive_retention.py``), the report builders the flow
test files share (``_covered``, ``_build``, ``_plan_usage``, ``_one``, moved
from ``tests/test_usage_flow.py``, #4259) and codex rollout lines. Rollout
line shapes follow a captured orchestrator rollout with every value replaced;
only the keys the reader looks at are kept.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from cw.event_archive_retention import EventHistory
from cw.models import OrchestratorEvent, OrchestratorEventType, SessionStatus, Stage
from cw.models.usage import UsageStage
from cw.usage_flow import build_flow_report
from tests._shared.session_seeding import _make_daemon_session, _make_usage, _tot

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

    from cw.models import Session
    from cw.models.usage import SessionUsage
    from cw.orchestrator_rollout import OrchestratorSummary
    from cw.usage_flow import FlowReport, TicketFlow

#: Window used across the flow tests: ``[WINDOW_START, WINDOW_END)``.
WINDOW_START = datetime(2026, 12, 1, 12, tzinfo=UTC)
WINDOW_END = datetime(2026, 12, 2, 12, tzinfo=UTC)
#: An instant inside the window and one before it.
IN_WINDOW = WINDOW_START + timedelta(hours=1)
BEFORE_WINDOW = WINDOW_START - timedelta(hours=1)

#: The ``blocker.details`` line prefix a terminal Plan Reviewer MUST_FIX uses.
MUST_FIX_LINE = "- Plan Reviewer [MUST_FIX] "


def _archive(events_dir: Path, day: str, body: str = "{}\n") -> Path:
    path = events_dir / f"inbox.{day}.jsonl"
    path.write_text(body)
    return path


def event(
    event_type: OrchestratorEventType,
    /,
    *,
    at: datetime = IN_WINDOW,
    event_id: str | None = None,
    **payload: object,
) -> OrchestratorEvent:
    """One event; ``client`` defaults to ``client-a``."""
    payload.setdefault("client", "client-a")
    fields: dict[str, object] = {
        "type": event_type,
        "payload": payload,
        "created_at": at,
    }
    if event_id is not None:
        fields["id"] = event_id
    return OrchestratorEvent.model_validate(fields)


def spawned(
    session_id: str,
    ticket: str = "T-1",
    *,
    at: datetime = IN_WINDOW,
    event_id: str | None = None,
    **kw: object,
) -> OrchestratorEvent:
    return event(
        OrchestratorEventType.SESSION_SPAWNED,
        at=at,
        event_id=event_id,
        ticket_id=ticket,
        session_id=session_id,
        lane="default",
        **kw,
    )


def requeued(
    ticket: str = "T-1",
    reason: str = "cli_requeue",
    *,
    at: datetime = IN_WINDOW,
    event_id: str | None = None,
    **kw: object,
) -> OrchestratorEvent:
    return event(
        OrchestratorEventType.TICKET_REQUEUED,
        at=at,
        event_id=event_id,
        ticket_id=ticket,
        from_stage="plan",
        to_stage="plan",
        reason=reason,
        regressed=False,
        **kw,
    )


def resolution(
    ticket: str = "T-1",
    digest: str = "d1",
    *,
    actor: str = "someone",
    at: datetime = IN_WINDOW,
    event_id: str | None = None,
    **kw: object,
) -> OrchestratorEvent:
    return event(
        OrchestratorEventType.OPERATOR_RESOLUTION_RECORDED,
        at=at,
        event_id=event_id,
        ticket_id=ticket,
        actor=actor,
        text_sha256=digest,
        **kw,
    )


def constraint(
    ticket: str = "T-1",
    kind: str = "operator",
    digest: str = "c1",
    *,
    actor: str = "someone",
    at: datetime = IN_WINDOW,
    event_id: str | None = None,
    **kw: object,
) -> OrchestratorEvent:
    return event(
        OrchestratorEventType.OPERATOR_CONSTRAINT_RECORDED,
        at=at,
        event_id=event_id,
        ticket_id=ticket,
        actor=actor,
        kind=kind,
        text_sha256=digest,
        **kw,
    )


def stage_changed(
    ticket: str = "T-1",
    *,
    old: str = "plan",
    new: str = "impl",
    direction: str = "advance",
    at: datetime = IN_WINDOW,
    event_id: str | None = None,
    **kw: object,
) -> OrchestratorEvent:
    return event(
        OrchestratorEventType.TASK_STAGE_CHANGED,
        at=at,
        event_id=event_id,
        ticket_id=ticket,
        old_stage=old,
        new_stage=new,
        direction=direction,
        **kw,
    )


def must_fix_entry(
    rule_id: str | None = None,
    kind: str = "gap",
    *,
    effective: str = "MUST_FIX",
    outside_delta: bool = False,
) -> dict[str, object]:
    """One ``must_fix`` entry of a ``plan.ledger_recorded`` review payload."""
    return {
        "rule_id": rule_id,
        "kind": kind,
        "effective_severity": effective,
        "outside_delta": outside_delta,
    }


def ledger_recorded(
    ticket: str = "T-1",
    action: str = "review",
    *,
    binding: bool = True,
    rule_bar_active: bool = False,
    decision_park: bool = False,
    must_fix: Iterable[dict[str, object]] = (),
    at: datetime = IN_WINDOW,
    event_id: str | None = None,
    **kw: object,
) -> OrchestratorEvent:
    """A ``plan.ledger_recorded`` event (#4259), shaped as the emitter writes it."""
    if action == "review":
        kw.update(
            binding=binding,
            rule_bar_active=rule_bar_active,
            decision_park=decision_park,
            must_fix=list(must_fix),
        )
    elif action == "decision_park":
        kw["decision_park"] = True
    return event(
        OrchestratorEventType.PLAN_LEDGER_RECORDED,
        at=at,
        event_id=event_id,
        ticket_id=ticket,
        action=action,
        **kw,
    )


def jsonl(events: Iterable[OrchestratorEvent]) -> str:
    return "".join(e.model_dump_json() + "\n" for e in events)


def flow_session(
    sid: str,
    *,
    ticket: str | None = "T-1",
    client: str = "client-a",
    stage: Stage | None = Stage.PLAN,
    usage: SessionUsage | None = None,
    started_at: datetime = IN_WINDOW,
    completed_at: datetime | None = IN_WINDOW,
    last_result: dict[str, object] | None = None,
    name: str | None = None,
) -> Session:
    """A daemon session for the flow fold; ``ticket=None`` names it ``fix-...``."""
    if name is None:
        name = (
            f"{client}/auto-dev/{ticket}" if ticket is not None else f"{client}/fix-X"
        )
    return _make_daemon_session(
        id=sid,
        name=name,
        client=client,
        stage=stage,
        usage=usage,
        status=SessionStatus.COMPLETED,
        started_at=started_at,
        completed_at=completed_at,
        last_result=last_result,
    )


def sentinel(
    status: str, reason: str | None = None, details: str = ""
) -> dict[str, object]:
    """A minimal ``last_result`` dict; a *reason* adds a blocker."""
    result: dict[str, object] = {"status": status, "ticket_id": "T-1"}
    if reason is not None:
        result["blocker"] = {"reason": reason, "details": details}
    return result


# --- report builders (moved from tests/test_usage_flow.py, #4259) -------------


def _covered(
    dispatched: Iterable[Session], events: Iterable[OrchestratorEvent] = ()
) -> EventHistory:
    return EventHistory(
        events=tuple(events),
        oldest=BEFORE_WINDOW,
        spawned_session_ids=frozenset(s.id for s in dispatched),
    )


def _build(
    *,
    completed: Sequence[Session] = (),
    dispatched: Sequence[Session] = (),
    events: Iterable[OrchestratorEvent] = (),
    history: EventHistory | None = None,
    orchestrator: OrchestratorSummary | None = None,
) -> FlowReport:
    return build_flow_report(
        completed=completed,
        dispatched=dispatched,
        known_session_ids=frozenset(s.id for s in (*completed, *dispatched)),
        history=history if history is not None else _covered(dispatched, events),
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        orchestrator=orchestrator,
    )


def _plan_usage(
    plan_turns: int, *, stations: int = 0, reviews: int = 0
) -> SessionUsage:
    by_stage = {UsageStage.PLAN: _tot(100, 10, cached=40, turns=plan_turns)}
    if stations:
        by_stage[UsageStage.PLAN_STATION] = _tot(50, 5, cached=10, turns=stations)
    if reviews:
        by_stage[UsageStage.REVIEW_ROLE] = _tot(20, 2, cached=0, turns=reviews)
    return _make_usage(by_model={"m": _tot(1, 1)}, by_stage=by_stage)


def _one(report: FlowReport) -> TicketFlow:
    assert len(report.tickets) == 1
    return report.tickets[0]


# --- codex rollout lines -----------------------------------------------------


def _ts(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def rollout_meta(at: datetime = BEFORE_WINDOW) -> dict[str, object]:
    return {
        "timestamp": _ts(at),
        "ordinal": 0,
        "type": "session_meta",
        "payload": {
            "account_scoped": False,
            "session_id": "meta-session",
            "id": "meta-id",
            "timestamp": _ts(at),
            "cwd": "/somewhere/private",
            "originator": "codex",
            "cli_version": "0.0.0",
            "source": "cli",
            "model_provider": "provider",
        },
    }


def rollout_tokens(
    at: datetime, *, inp: int, cached: int, out: int
) -> dict[str, object]:
    usage = {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": 0,
        "output_tokens": out,
        "reasoning_output_tokens": 0,
        "total_tokens": inp + out,
    }
    return {
        "timestamp": _ts(at),
        "ordinal": 1,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "total_token_usage": usage,
                "last_token_usage": usage,
                "last_usage_includes_reasoning": True,
                "model_context_window": 1000,
            },
            "rate_limits": {
                "limit_id": "limit",
                "limit_name": None,
                "primary": {"used_percent": 1.0, "window_minutes": 1, "resets_at": 1},
                "secondary": None,
                "plan_type": "plan",
                "rate_limit_reached_type": None,
            },
        },
    }


def rollout_user(at: datetime, item_id: str, text: str) -> dict[str, object]:
    return {
        "timestamp": _ts(at),
        "ordinal": 2,
        "type": "event_msg",
        "payload": {
            "type": "item_completed",
            "thread_id": "thread",
            "turn_id": "turn",
            "item": {
                "type": "UserMessage",
                "id": item_id,
                "client_id": "client-msg",
                "content": [{"type": "text", "text": text, "text_elements": []}],
            },
            "started_at_ms": 1,
            "completed_at_ms": 2,
        },
    }


def rollout_reply(at: datetime, item_id: str) -> dict[str, object]:
    return rollout_user(
        at,
        item_id,
        "<send_user_message_question_reply>secret answer"
        "</send_user_message_question_reply>",
    )


def rollout_ask(
    at: datetime, name: str = "request_user_input_async"
) -> dict[str, object]:
    return {
        "timestamp": _ts(at),
        "ordinal": 3,
        "type": "response_item",
        "payload": {
            "type": "function_call",
            "status": "completed",
            "id": "fc",
            "name": name,
            "arguments": "{}",
            "call_id": "call",
            "internal_chat_message_metadata_passthrough": {
                "turn_id": "turn",
                "create_time": 1.0,
            },
        },
        "metadata": {
            "history_sequence": 1,
            "sampled_through_sequence": 1,
            "client_authored": False,
            "user_input_order": 1,
        },
    }


def write_rollout(
    path: Path,
    records: Iterable[dict[str, object]],
    *,
    ensure_ascii: bool = True,
) -> Path:
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=ensure_ascii) + "\n" for r in records),
        encoding="utf-8",
    )
    return path
