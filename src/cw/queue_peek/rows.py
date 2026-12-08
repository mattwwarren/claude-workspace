"""Report rows for ``cw queue peek``.

Enumerates the RUNNING and BLOCKED_ON_USER tasks and builds one report dict
per task from its transcript (via ``locate`` and ``parse``), its PR state
(via ``gh``) and the ``ladder`` recommendation.

The names below are imported into this module's namespace on purpose:
``build_peek_rows`` / ``format_row`` / ``gh_pr_state`` look them up here, so
tests patch them as ``cw.queue_peek.rows.<name>``.

A row names a PR only on ownership evidence (#3988): the sentinel's PR, the
row's own ``pr_url``, or a ``gh pr create`` PR verified on the ticket's branch
(``pr_owner``). A PR link the session merely read is never attributed.
A sentinel PR or ``gh pr create`` result older than the session's claim is
ignored (#4151); the row's own ``pr_url`` is not dated.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from cw.dev_queue import list_tickets
from cw.dev_queue.next_commands import red_recover_command
from cw.dev_queue.shipped_red import is_red_shipped_row, red_breadcrumbs
from cw.gh import _fetch_pr_state
from cw.models import QueueItemStatus, TicketTask
from cw.opencode_runner import OPENCODE_LOG_RELATIVE_PATH
from cw.queue_peek.ladder import IDLE_PEEK_MIN, recommend
from cw.queue_peek.locate import (
    _compute_jsonl_idle_min,
    _is_known_idless_session,
    _load_session_refs,
    _load_session_refs_index,
    _parse_started_at,
    find_transcript_for_ticket,
)
from cw.queue_peek.parse import (
    _newest_subagent_ts,
    parse_opencode_transcript,
    parse_transcript,
)
from cw.queue_peek.pr_owner import resolve_owned_pr
from cw.queue_peek_convergence import convergence_peek_override
from cw.queue_rows import _is_fix_dispatch_held

RECOMMEND_BLIND = "PEEK-BLIND"
# A row parked awaiting an operator answer (#2212). Like RECOMMEND_BLIND this
# is produced outside the WAIT/PEEK/STOP ladder -- a dedicated branch that
# returns before recommend() is called at all, with no numeric thresholds.
RECOMMEND_AWAITING_OPERATOR = "AWAITING_OPERATOR"

# A COMPLETED shipped PR whose required check failed (#2945): not a stop
# candidate, the session finished; the operator runs `recover-red-pr`.
RECOMMEND_RED_SHIPPED_PR = "RED_SHIPPED_PR"
_AWAITING_OPERATOR_FALLBACK_REASON = "parked, no answer yet"
# Blind reasons for a matched Session with no Claude ids (#2417); only the
# handle-less one may claim "never started".
_BLIND_REASON_NEVER_STARTED = "blind — never started"
_BLIND_REASON_LOCAL_HANDLE = (
    "blind — no Claude transcript (local process handle present)"
)
_SIGNAL_SOURCE_BLIND = "blind"
_SIGNAL_SOURCE_TRANSCRIPT = "transcript"
_SIGNAL_SOURCE_PARKED = "parked"
_SIGNAL_SOURCE_FIX_LOOP = "fix_loop"


def is_peek_row(t: TicketTask) -> bool:
    """Whether `cw queue peek` reports on *t*.

    RUNNING; BLOCKED_ON_USER (joined in #2212: the park path already recorded
    "awaiting operator," but peek only ever queried RUNNING); or a COMPLETED
    shipped row whose PR has an open red-PR episode (#2945), or any row whose
    recovery PR still owes an auto-merge re-arm (#2993).
    AWAITING_OPERATOR_SIGNOFF is deliberately NOT here -- that is RFC 0007's
    distinct ship-signoff park (#990), not an unanswered question.
    """
    return (
        t.status
        in {
            QueueItemStatus.RUNNING,
            QueueItemStatus.BLOCKED_ON_USER,
        }
        or is_red_shipped_row(t)
        or t.auto_merge_rearm_owed_at is not None
    )


def _rearm_owed_fields(t: TicketTask) -> dict[str, Any]:
    """The row marker exposed by every queue-peek representation."""
    if t.auto_merge_rearm_owed_at is None:
        return {}
    return {
        "auto_merge_rearm_owed": True,
        "auto_merge_rearm_owed_at": t.auto_merge_rearm_owed_at.isoformat(),
        "auto_merge_rearm_pr_url": t.auto_merge_rearm_pr_url or t.pr_url,
    }


def _stop_continuation_fields(t: TicketTask) -> dict[str, Any]:
    """The auto-continuation count (GitHub #2348), omitted until a continuation ran.

    Omitted when unset so every existing row representation stays byte-identical.
    """
    if t.stop_continuations is None:
        return {}
    return {"stop_continuations": t.stop_continuations}


def load_attention_tasks(client: str | None) -> list[TicketTask]:
    """Return the peek tasks (see :func:`is_peek_row`), optionally by client."""
    return [t for t in list_tickets(client) if is_peek_row(t)]


def gh_pr_state(pr_number: int) -> str:
    """Return OPEN | MERGED | CLOSED | UNKNOWN for the given PR number."""
    try:
        return _fetch_pr_state(pr_number, timeout=10) or "UNKNOWN"
    except FileNotFoundError:
        return "UNKNOWN"


def minutes_since(iso_ts: str | None, now: dt.datetime) -> float | None:
    """Return minutes elapsed since *iso_ts*, or None if unparseable.

    A naive (tz-less) *iso_ts* is coerced to UTC, mirroring
    ``_parse_started_at``'s coercion — CW_STATE's ``started_at`` can be a
    naive ISO string in practice.
    """
    if not iso_ts:
        return None
    try:
        ts = dt.datetime.fromisoformat(iso_ts)
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=dt.UTC)
    return (now - ts).total_seconds() / 60.0


def _awaiting_operator_reason(t: TicketTask) -> str:
    """Return the reason a parked row is waiting, in source-priority order.

    ``disposition`` first because the primary park path -- the worker's own
    ``cw signal-park`` marker routed through ``_route_stopped_without_sentinel``
    -- stamps only that field: ``transition_task_status`` is called there
    without a ``blocked_reason=`` kwarg and unconditionally clears
    ``advisory_note`` on every call. ``blocked_reason`` and ``advisory_note``
    are stamped by the dispatch claim/routing call sites instead, so they stay
    in the chain but cannot lead it.
    """
    return (
        t.disposition
        or t.blocked_reason
        or t.advisory_note
        or _AWAITING_OPERATOR_FALLBACK_REASON
    )


def _awaiting_operator_row(t: TicketTask) -> dict[str, Any]:
    """Build the report dict for a BLOCKED_ON_USER row (#2212).

    Returns before the age/idle ladder runs: a parked row is *supposed* to be
    idle, so scoring it would report false precision and could recommend a
    STOP for a session that is behaving correctly.
    """
    reason = _awaiting_operator_reason(t)
    owed_pr_url = t.auto_merge_rearm_pr_url or t.pr_url
    owed_pr_state = (
        t.auto_merge_rearm_pr_state
        if t.auto_merge_rearm_pr_state is not None
        else t.pr_state
    )
    if t.auto_merge_rearm_owed_at is not None:
        reason += (
            f"; PR {owed_pr_url} auto-merge re-arm owed since "
            f"{t.auto_merge_rearm_owed_at.isoformat()}"
        )
    return {
        "ticket": t.ticket_id,
        "session": (t.session_id or "-")[:12],
        "client": t.client,
        "attempts": t.attempts,
        "unproductive_attempts": t.unproductive_attempts,
        "age_min": None,
        "idle_min": None,
        "stage": None,
        "status": None,
        "pr": (owed_pr_url if t.auto_merge_rearm_owed_at is not None else None),
        "pr_state": (
            owed_pr_state.state
            if t.auto_merge_rearm_owed_at is not None
            and owed_pr_state is not None
            and (owed_pr_url == t.pr_url or t.pr_url is None)
            else None
        ),
        "recommend": RECOMMEND_AWAITING_OPERATOR,
        "reason": reason,
        "signal_source": _SIGNAL_SOURCE_PARKED,
        "jsonl_idle_min": None,
        "stage_high_water": t.stage_high_water,
        "pipeline_stage": t.stage,
        **_rearm_owed_fields(t),
        **_stop_continuation_fields(t),
    }


def _rearm_owed_row(t: TicketTask) -> dict[str, Any]:
    """Build a session-free peek row for a completed/cancelled owed PR."""
    row = _awaiting_operator_row(t)
    owed_at = t.auto_merge_rearm_owed_at
    if owed_at is None:
        return row
    row["status"] = t.status.value
    row["stage"] = t.stage.value
    owed_pr_url = t.auto_merge_rearm_pr_url or t.pr_url
    row["pr"] = owed_pr_url
    owed_pr_state = t.auto_merge_rearm_pr_state or (
        t.pr_state if t.pr_url is None or t.pr_url == owed_pr_url else None
    )
    row["pr_state"] = owed_pr_state.state if owed_pr_state is not None else None
    row["recommend"] = "REARM_OWED"
    row["reason"] = (
        f"PR auto-merge re-arm owed for {owed_pr_url} since {owed_at.isoformat()}; "
        "inspect the PR or requeue the row through cw"
    )
    return row


def _fix_agent_row(t: TicketTask) -> dict[str, Any]:
    """Report row for a RUNNING row mid fix-loop handoff (#3963).

    The row stays bound to its completed review session, so the transcript
    verdict would describe the wrong session. The verdict is a fixed WAIT,
    decided before any transcript lookup, and the `session` column names the
    fix agent instead. ``fix_agent_session`` and ``fix_dispatch_pending`` are
    emitted only on this shape, so every other row is unchanged.
    """
    fix_id = t.fix_dispatch_session_id
    row = _awaiting_operator_row(t)
    row["recommend"] = "WAIT"
    row["session"] = (fix_id or "-")[:12]
    if fix_id is not None:
        reason = (
            f"fix agent running: session `{fix_id}`; the row stays bound to review"
            f" session `{t.session_id}` until it ends"
        )
    else:
        reason = "fix agent dispatch pending, no fix session yet"
    row["reason"] = reason
    row["signal_source"] = _SIGNAL_SOURCE_FIX_LOOP
    row["fix_agent_session"] = fix_id
    row["fix_dispatch_pending"] = t.pending_fix_dispatch is not None
    return row


def format_row(t: TicketTask, info: dict[str, Any], now: dt.datetime) -> dict[str, Any]:
    """Build a report dict for one RUNNING or BLOCKED_ON_USER task."""
    if t.status is QueueItemStatus.BLOCKED_ON_USER:
        return _awaiting_operator_row(t)
    if t.status is QueueItemStatus.RUNNING and _is_fix_dispatch_held(t):
        return _fix_agent_row(t)

    signal_source: str = info.get("signal_source", _SIGNAL_SOURCE_TRANSCRIPT)
    jsonl_idle_min: float | None = info.get("jsonl_idle_min")

    if signal_source == _SIGNAL_SOURCE_BLIND:
        blind_reason: str | None = info.get("blind_reason")
        if blind_reason is not None:
            reason = blind_reason
        elif jsonl_idle_min is not None:
            reason = f"no resolvable transcript; newest jsonl {jsonl_idle_min:.0f}m ago"
        else:
            reason = "no resolvable transcript; none found"
        return {
            "ticket": t.ticket_id,
            "session": (t.session_id or "-")[:12],
            "client": t.client,
            "attempts": t.attempts,
            "unproductive_attempts": t.unproductive_attempts,
            "age_min": None,
            "idle_min": None,
            "stage": None,
            "status": None,
            "pr": None,
            "pr_state": None,
            "recommend": RECOMMEND_BLIND,
            "reason": reason,
            "signal_source": signal_source,
            "jsonl_idle_min": jsonl_idle_min,
            "stage_high_water": t.stage_high_water,
            "pipeline_stage": t.stage,
            **_rearm_owed_fields(t),
            **_stop_continuation_fields(t),
        }

    claim_age = minutes_since(info.get("claim_started_at"), now)
    age = (
        claim_age
        if claim_age is not None
        else minutes_since(info.get("first_user_ts"), now)
    )
    idle = minutes_since(info.get("last_asst_ts"), now)
    if claim_age is not None and idle is not None and age is not None and idle > age:
        # The transcript's last-assistant timestamp predates the session's own
        # claim time — a logical contradiction proving it belongs to a stale,
        # reused-worktree transcript rather than this session.
        idle = None
    child_idle = minutes_since(info.get("subagent_last_asst_ts"), now)
    child_active = child_idle is not None and (idle is None or child_idle < idle)
    if child_active:
        idle = child_idle
    pr_state = None
    if info.get("last_pr_number"):
        pr_state = info.get("last_pr_state") or gh_pr_state(info["last_pr_number"])
    rec, reason = recommend(
        age_min=age,
        idle_min=idle,
        pr_state=pr_state,
        sentinel_status=info.get("last_sentinel_status"),
        unproductive_attempts=t.unproductive_attempts,
        stage_high_water=t.stage_high_water,
        usage_limit_detected=info.get("usage_limit_detected", False),
        child_active=child_active,
    )
    # Clean-mode convergence exemption (#2787): sees the bare ladder reason,
    # before the child suffix below is appended to whatever results.
    override = convergence_peek_override(
        t, rec, reason, idle_min=idle, idle_live_max_min=IDLE_PEEK_MIN
    )
    if override is not None:
        rec, reason = override
    if child_active:
        reason = (
            f"{reason}; child subagent active {child_idle:.1f}m ago — "
            "waiting on it, not idle"
        )
    return {
        "ticket": t.ticket_id,
        "session": (t.session_id or "-")[:12],
        "client": t.client,
        "attempts": t.attempts,
        "unproductive_attempts": t.unproductive_attempts,
        "age_min": round(age, 1) if age is not None else None,
        "idle_min": round(idle, 1) if idle is not None else None,
        "stage": info.get("last_sentinel_stage"),
        "status": info.get("last_sentinel_status"),
        "pr": info.get("last_pr_number"),
        "pr_state": pr_state,
        "recommend": rec,
        "reason": reason,
        "signal_source": signal_source,
        "jsonl_idle_min": None,
        "stage_high_water": t.stage_high_water,
        "pipeline_stage": t.stage,
        **_rearm_owed_fields(t),
        **_stop_continuation_fields(t),
    }


def _predates_claim(evidence_ts: str | None, claim_started_at: str | None) -> bool:
    """Whether transcript evidence is older than the session's claim (#4151).

    An unknown claim time dates nothing, the same way the idle clamp treats a
    missing claim; with a known one, undated evidence counts as older.
    """
    return _parse_started_at(evidence_ts) < _parse_started_at(claim_started_at)


def _attribute_pr(t: TicketTask, info: dict[str, Any]) -> None:
    """Fill ``last_pr_number`` (and a verified ``last_pr_state``) from evidence.

    Each evidence item is dated against ``claim_started_at`` (#4151): a sentinel
    PR, and a ``gh pr create`` result, that predate the claim belong to an
    earlier attempt on a reused worktree and are dropped. Does nothing when the
    sentinel already named a live PR. Otherwise asks ``resolve_owned_pr``; no
    ownership evidence leaves the row without a PR.
    """
    claim = info.get("claim_started_at")
    if info.get("last_pr_number") and _predates_claim(
        info.get("last_sentinel_ts"), claim
    ):
        info["last_pr_number"] = None
    if info.get("last_pr_number"):
        return
    create_ref = info.get("pr_create_ref")
    if _predates_claim(info.get("pr_create_ts"), claim):
        create_ref = None
    owned = resolve_owned_pr(t, create_ref)
    if owned is None:
        return
    info["last_pr_number"] = owned.number
    if owned.state is not None:
        info["last_pr_state"] = owned.state


def _red_shipped_pr_row(t: TicketTask) -> dict[str, Any]:
    """Build the report dict for a red shipped PR (#2945), like the parked row."""
    checks = red_breadcrumbs(t.shipped_red.required_checks if t.shipped_red else [])
    row = _awaiting_operator_row(t)
    row["recommend"] = RECOMMEND_RED_SHIPPED_PR
    row["reason"] = (
        f"shipped PR {t.pr_url}: required check(s) failing: {checks};"
        f" run {red_recover_command(t)} (session finished, not a stop candidate)"
    )
    return row


def build_peek_rows(client: str | None, now: dt.datetime) -> list[dict[str, Any]]:
    """Enumerate RUNNING, BLOCKED_ON_USER and red-shipped-PR tasks, one row each.

    CW_STATE is parsed at most once per call, for the RUNNING tasks' session
    ids; parked and red-shipped rows never read it (#2935).
    """
    tasks = load_attention_tasks(client)
    refs_index = _load_session_refs_index(
        t.session_id for t in tasks if t.status is QueueItemStatus.RUNNING
    )
    rows = []
    for t in tasks:
        if is_red_shipped_row(t):
            rows.append(_red_shipped_pr_row(t))
            continue
        if t.auto_merge_rearm_owed_at is not None and t.status not in {
            QueueItemStatus.RUNNING,
            QueueItemStatus.BLOCKED_ON_USER,
        }:
            rows.append(_rearm_owed_row(t))
            continue
        if t.status is QueueItemStatus.BLOCKED_ON_USER:
            # No transcript lookup: the row's verdict comes from the queue
            # row itself, and a parked session's transcript timestamps carry
            # no signal the AWAITING_OPERATOR branch would read.
            rows.append(_awaiting_operator_row(t))
            continue
        if t.status is QueueItemStatus.RUNNING and _is_fix_dispatch_held(t):
            # No transcript lookup, parse or gh call: the verdict is fixed (#3963).
            rows.append(_fix_agent_row(t))
            continue
        transcript = find_transcript_for_ticket(
            str(t.ticket_id), t.session_id, t.worktree_path, refs_index=refs_index
        )
        refs = _load_session_refs(t.session_id, refs_index)
        if transcript is not None:
            if transcript.name == OPENCODE_LOG_RELATIVE_PATH.name:
                info: dict[str, Any] = parse_opencode_transcript(
                    transcript, str(t.ticket_id)
                )
            else:
                info = parse_transcript(transcript)
                info["subagent_last_asst_ts"] = _newest_subagent_ts(
                    transcript.parent, refs.get("claude_session_id")
                )
            info["signal_source"] = _SIGNAL_SOURCE_TRANSCRIPT
            info["jsonl_idle_min"] = None
            info["claim_started_at"] = refs.get("started_at")
            _attribute_pr(t, info)
        elif _is_known_idless_session(refs):
            # No mtime scan either: it would report an earlier stage's idle age.
            info = {
                "signal_source": _SIGNAL_SOURCE_BLIND,
                "jsonl_idle_min": None,
                "blind_reason": (
                    _BLIND_REASON_LOCAL_HANDLE
                    if refs.get("local_liveness")
                    else _BLIND_REASON_NEVER_STARTED
                ),
            }
        else:
            info = {
                "signal_source": _SIGNAL_SOURCE_BLIND,
                "jsonl_idle_min": _compute_jsonl_idle_min(
                    t, now, refs_index=refs_index
                ),
            }
        rows.append(format_row(t, info, now))
    return rows
