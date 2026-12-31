"""Tests for cw.codex_plan._resume: the codex PLAN resumed round (#3464).

Run-level tests drive ``run_codex_plan_stage`` through the run tests' own
harness (GitHub target, so the GitHub rule set), scripting the snapshot read
``gh issue view 42 --json title,body,url,comments`` from the observed
envelope. Unit-level tests drive :func:`resume_gate` with a tracker state the
``_tracker`` functions computed under an explicit :class:`SnapshotContext`.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from freezegun import freeze_time

from cw.codex_plan._decisions import note_answered_decisions
from cw.codex_plan._draft_store import pre_turn_draft_path
from cw.codex_plan._exits import _Exit
from cw.codex_plan._plan_record import PLAN_SPEC_FRICTION_PREFIX
from cw.codex_plan._reemit import REEMIT_HEADER
from cw.codex_plan._result import (
    PLAN_MD_RELATIVE_PATH,
    RESUME_FRICTION,
    STAGE_PLAN_GENERATED,
    ResumeDraft,
    write_plan_draft,
)
from cw.codex_plan._resume import (
    APPROVED_FINGERPRINT_MATCH,
    APPROVED_FINGERPRINT_MISMATCH,
    NO_APPROVAL_EVIDENCE,
    NO_SCOPE_TIER,
    RoundBook,
    fast_path_reason,
    resume_gate,
    source_park,
    tracker_state,
)
from cw.codex_plan._revise import REVISION_HEADER
from cw.codex_plan._run import _McpTarget, _Run
from cw.codex_plan._settle import DEFERRED_STUB, SettleOutcome
from cw.codex_plan._text_turn import RevisionOutcome
from cw.codex_plan._turn_io import (
    APPROVED_DRAFT_COMPLETED,
    DRAFT_NOT_RESTORED_PREFIX,
    SNAPSHOT_NOT_REFRESHED,
    record_ticket_snapshot,
)
from cw.codex_review import CODEX_MODEL_CAPACITY
from cw.codex_runner import CodexRunResult
from cw.context_queue_metadata import operator_resolutions_source
from cw.dev_queue import load_dev_queue
from cw.events import read_events
from cw.exceptions import CwError, LockTimeoutError
from cw.gh import AGENT_COMMENT_MARKER
from cw.models import OrchestratorEventType, Stage
from cw.models.operator_resolution import OperatorResolution
from cw.models.posted_comment import ClaimedComment
from cw.plan_files import parse_plan_files_modified, parse_plan_lines_estimate
from cw.plan_fingerprint import (
    LeadingBlock,
    ResolutionsAttempt,
    compute_body_sha,
    compute_plan_draft_fingerprint,
    parse_leading_block,
    render_leading_block,
)
from cw.plan_review import (
    PLAN_RULE_DOWNGRADE_FRICTION_PREFIX,
    PLAN_STATION_WRITE_RESTORED_PREFIX,
)
from cw.ticket_snapshot import SnapshotContext, write_snapshot
from cw.ticket_snapshot._fetch import StdinComment, StdinDocument
from cw.ticket_snapshot._pending import append_pending
from cw.tracker import TRACKER_LINEAR
from tests._backend_mcp_helpers import codex_tracker_client
from tests._review_convergence_helpers import codex_audit_fixture
from tests._shared.codex_limit_streams import USAGE_LIMIT_MESSAGE, usage_limit_result
from tests._shared.plan_round_harness import redispatch
from tests._shared.ticket_context import (
    _AUTHORED_BODY,
    issue_api_args,
    issue_envelope_json,
    issue_object_json,
    make_comment,
    make_snapshot_from,
)
from tests._ticket_view_helpers import make_task
from tests._tool_fakes import (
    CodexAnswer,
    ScriptedCodexRunner,
    plan_sentinel,
    plan_turn_result,
    revise_turn_result,
    station_findings_doc,
    stdin_contains,
)
from tests.test_codex_plan_run import (
    PLAN_TURN,
    TICKET,
    Harness,
    _other_tracker,
    _switching,
    _writing,
    add_stations,
    add_turn,
    harness,
    stage_events,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_plan._turn_io import TrackerState
    from cw.ticket_snapshot import SnapshotComment
    from tests._tool_fakes import CodexAnswer, CodexReply

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")
__all__ = ["harness"]

MARKER = "<!-- auto-dev-preflight-resolutions -->"
_VIEW = ("issue", "view", TICKET, "--json", "title,body,url,comments")
_APPROVED_AT = datetime(2026, 11, 10, tzinfo=UTC)
_LEASE_FUTURE = "2026-11-10T12:10:00Z"
_LEASE_PAST = "2026-11-10T11:00:00Z"
_NOW = "2026-11-10 12:00:00"

BODY = (
    "## Summary\n\nAdd the widget.\n\n**Scope tier:** large\n\n"
    "## Patterns Found\n\n- none\n\n## Touch-point Contract\n\n- none\n\n"
    "## Files Modified\n\n- src/cw/widget.py (~40 lines)\n"
    "- src/cw/other.py (~-5 lines net, plus ~9 added)\n\n"
    "## Non-Goals\n\n- none\n\n"
    "## Self-Verified Premises\n\n- X holds — Evidence: y\n\n"
    "## Pre-flight Resolution Conformance\n\n- R1 [SATISFIED]\n\n"
    "## Ambiguities\n\nNO_AMBIGUITIES\n"
)
REVISED = BODY.replace("Add the widget.", "Add the revised widget.")
_PARK_TURN: dict[str, Any] = {
    "status": "ambiguities_pending_resolution",
    "ambiguities": [{"question": "Which store?"}],
    "next_actions": ["user_resolve_ambiguities"],
}
_NONE_FP = f"operator_comment=none|body_sha={compute_body_sha(_AUTHORED_BODY)}"


_PARK_BODY = (
    f"## Pending Verification Scan\n\n1. Which store?\n2. Which cache?\n\n"
    f"{AGENT_COMMENT_MARKER}"
)
_URL_CLAIM = "https://github.com/OWNER/REPO/issues/42#issuecomment-900"
_URL_POST = "https://linear.example/ABC-42#comment-1"
_OLD = "2026-11-01T00:00:00Z"
_NEW = "2026-11-02T00:00:00Z"


# --- helpers -------------------------------------------------------------------


def _seed(h: Harness, block: LeadingBlock, body: str = BODY) -> None:
    path = h.draft_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_leading_block(block) + body, encoding="utf-8")


def _book(h: Harness) -> LeadingBlock:
    return parse_leading_block(h.draft_path().read_text(encoding="utf-8"))


def _snap(
    h: Harness,
    comments: tuple[tuple[str, str, str], ...] = (),
    body: str | None = None,
    association: str | None = "OWNER",
) -> None:
    h.gh.reply(*_VIEW, stdout=issue_envelope_json(comments, body=body))
    h.gh.reply(*issue_api_args(TICKET), stdout=issue_object_json(association))


def _approve(body: str = BODY) -> dict[str, object]:
    return {
        "plan_approved_at": _APPROVED_AT,
        "plan_approved_fingerprint": compute_plan_draft_fingerprint(body),
    }


def _rows(*texts: str) -> dict[str, object]:
    return {
        "operator_resolutions": [
            OperatorResolution(text=t, recorded_at=_APPROVED_AT, actor="op", round=i)
            for i, t in enumerate(texts, 1)
        ]
    }


def _revision(h: Harness, text: str | CodexReply = REVISED) -> None:
    reply = revise_turn_result(text) if isinstance(text, str) else text
    h.runner.add(stdin_contains(REVISION_HEADER), reply)


def _revision_calls(h: Harness) -> list[dict[str, object]]:
    return [c for c in h.runner.calls if REVISION_HEADER in str(c["stdin"])]


def _revoked() -> list[dict[str, Any]]:
    return [
        e.payload
        for e in read_events(event_types=[OrchestratorEventType.PLAN_APPROVAL_REVOKED])
    ]


def _row() -> Any:
    (task,) = load_dev_queue().tasks
    return task


def _marker_comment(comment_id: str, created: str) -> tuple[str, str, str]:
    return (comment_id, f"Answers\n{MARKER}\nR1: use redis", created)


_WAIT_ADVICE = "re-dispatch once the ticket snapshot"


def _assert_parked_unobserved(
    h: Harness, result: Any, applied: str, before: str, *, waits: bool = True
) -> None:
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    assert result.blocker.retry_eligible is True
    assert result.stage_reached == "stage1_plan"
    assert applied in result.blocker.details
    assert "approval stands" in result.blocker.details
    assert (_WAIT_ADVICE in result.blocker.details) is waits
    assert "cw dev-queue resolve" in result.blocker.details
    assert any(
        f.startswith("resolutions-source-unobserved: ")
        for f in result.friction_highlights
    )
    assert h.plan_calls == []
    assert h.runner.calls == []
    assert _revoked() == []
    assert _row().plan_approved_fingerprint is not None
    assert h.draft_path().read_text(encoding="utf-8") == before
    assert result.plan_draft_fingerprint == compute_plan_draft_fingerprint(before)


# --- fast path -----------------------------------------------------------------


@freeze_time(_NOW)
def test_the_fast_path_takes_the_approved_draft_with_no_turn(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates=_approve())
    _seed(h, LeadingBlock(scan_round=1, applied="none"))
    _snap(h)
    add_stations(h.runner)
    result = h.run()
    assert h.plan_calls == []
    assert len(h.runner.calls) == 2
    skipped = [
        p
        for t, p, _ in stage_events()
        if p.get("stage", "") == "s1_ambiguity_scan_skipped"
    ]
    assert skipped == [
        {
            "session_id": "sess-1",
            "ticket_id": TICKET,
            "client": _row().client,
            "stage": "s1_ambiguity_scan_skipped",
            "prev_stage": "s1_plan_generated",
            "reason": "approved_fingerprint_match",
            "started_at": "2026-11-10T12:00:00Z",
        }
    ]
    assert not [
        p for _, p, _ in stage_events() if "scan_complete" in p.get("stage", "")
    ]
    assert result.status == "stage_complete"
    assert result.plan_draft_fingerprint == compute_plan_draft_fingerprint(BODY)
    assert result.plan_source == "generated"
    assert result.scope.tier == "large"
    assert result.scope.files == len(parse_plan_files_modified(BODY)) == 2
    assert result.scope.lines_estimate == parse_plan_lines_estimate(BODY) == 35
    assert result.health.lowest_agent_confidence is None
    assert RESUME_FRICTION in result.friction_highlights
    assert result.resolution_consumed is False
    plan = (h.worktree / PLAN_MD_RELATIVE_PATH).read_text(encoding="utf-8")
    assert plan.endswith(BODY)


def test_a_fast_path_station_block_keeps_the_body(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates=_approve())
    _seed(h, LeadingBlock())
    _snap(h)
    add_stations(
        h.runner,
        soundness=station_findings_doc("Plan Soundness Reviewer", severity="MUST_FIX"),
    )
    result = h.run()
    assert result.status == "blocked"
    assert h.plan_calls == []
    assert result.plan_draft_fingerprint == compute_plan_draft_fingerprint(BODY)
    assert h.draft_path().read_text(encoding="utf-8").endswith(BODY)


@pytest.mark.parametrize(
    ("updates", "body"),
    [
        (
            {"plan_approved_at": _APPROVED_AT, "plan_approved_fingerprint": "c" * 64},
            BODY,
        ),
        ({}, BODY),
        (
            _approve(BODY.replace("**Scope tier:** large", "")),
            BODY.replace("**Scope tier:** large", ""),
        ),
    ],
    ids=["mismatch", "no-approval", "no-tier"],
)
def test_without_the_fast_path_the_scan_turn_runs(
    harness: Callable[..., Harness], updates: dict[str, object], body: str
) -> None:
    h = harness(task_updates=updates)
    _seed(h, LeadingBlock(), body)
    _snap(h)
    add_turn(h.runner, body, tier="large")
    # A tier-less scan is a repairable format defect (#4247): one re-emit that
    # restores the tier line answers, then the stations see the repaired plan.
    h.runner.add(stdin_contains(REEMIT_HEADER), revise_turn_result(BODY))
    add_stations(h.runner)
    h.run()
    assert len(h.plan_calls) == 1


@freeze_time(_NOW)
def test_the_fast_path_draft_gets_no_pre_gate_re_emit(
    harness: Callable[..., Harness],
) -> None:
    """#4247: an approved draft is taken as is. A format defect blocks without the
    re-emit turn, because the fast path runs no scan to repair."""
    doubled = BODY.replace(
        "**Scope tier:** large", "**Scope tier:** large\n\n**Scope tier:** large"
    )
    h = harness(task_updates=_approve(doubled))
    _seed(h, LeadingBlock(scan_round=1, applied="none"), doubled)
    _snap(h)
    result = h.run()
    assert h.plan_calls == []
    assert [c for c in h.runner.calls if REEMIT_HEADER in str(c["stdin"])] == []
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "codex_plan_gate_failed"


def test_a_resolutions_revision_heading_re_emit_spends_the_dispatch_budget(
    harness: Callable[..., Harness],
) -> None:
    """#4247: the budget is one per dispatch, so the tier-less scan that follows a
    re-emitted resolutions revision blocks."""
    h = harness(task_updates=_rows("use redis"))
    _seed(h, LeadingBlock(applied="none"))
    _snap(h)
    _revision(h, REVISED.replace("## Non-Goals", "## Non-goals"))
    h.runner.add(stdin_contains(REEMIT_HEADER), revise_turn_result(REVISED))
    add_turn(h.runner, REVISED.replace("**Scope tier:** large", ""), tier="large")
    result = h.run()
    assert len([c for c in h.runner.calls if REEMIT_HEADER in str(c["stdin"])]) == 1
    assert _book(h).attempted == ResolutionsAttempt(_row_source(), "succeeded")
    assert result.blocker is not None
    assert result.blocker.reason == "codex_plan_gate_failed"


def test_fast_path_reason_names_each_case() -> None:
    task = make_task()
    assert fast_path_reason(task, BODY) == NO_APPROVAL_EVIDENCE
    approved = task.model_copy(update=_approve())
    assert fast_path_reason(approved, BODY) == APPROVED_FINGERPRINT_MATCH
    assert fast_path_reason(approved, REVISED) == APPROVED_FINGERPRINT_MISMATCH
    no_tier = BODY.replace("**Scope tier:** large", "")
    assert fast_path_reason(task.model_copy(update=_approve(no_tier)), no_tier) == (
        NO_SCOPE_TIER
    )


@pytest.mark.parametrize("applied", [None, "none", "row:1:" + "a" * 64])
def test_an_unavailable_snapshot_runs_the_scan_and_carries_the_stale_line(
    harness: Callable[..., Harness], applied: str | None
) -> None:
    h = harness(task_updates=_approve())
    stale = f"operator_comment=old|body_sha={'b' * 64}"
    _seed(h, LeadingBlock(scan_round=1, last_evaluated=stale, applied=applied))
    add_stations(add_turn(h.runner, BODY, tier="large", **_PARK_TURN))
    result = h.run()
    assert len(h.plan_calls) == 1
    assert result.status == "ambiguities_pending_resolution"
    book = _book(h)
    assert book.last_evaluated == stale
    assert book.scan_round == 2
    assert not [p for _, p, _ in stage_events() if "skipped" in p.get("stage", "")]


# --- round cap -----------------------------------------------------------------


@pytest.mark.parametrize(("seeded", "written"), [(0, 1), (1, 2)])
def test_an_exit_park_increments_the_round(
    harness: Callable[..., Harness], seeded: int, written: int
) -> None:
    h = harness()
    _seed(h, LeadingBlock(scan_round=seeded, last_evaluated=_NONE_FP, applied="none"))
    _snap(h)
    add_stations(add_turn(h.runner, BODY, tier="large", **_PARK_TURN))
    result = h.run()
    assert result.status == "ambiguities_pending_resolution"
    first = h.draft_path().read_text(encoding="utf-8").splitlines()[0]
    assert first == f"<!-- plan-stage-scan-round: {written} -->"


@freeze_time(_NOW)
def test_the_round_cap_blocks_unconverged_through_the_consolidated_park(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    _seed(h, LeadingBlock(scan_round=2, last_evaluated=_NONE_FP, applied="none"))
    _snap(h)
    add_stations(add_turn(h.runner, BODY, tier="large", **_PARK_TURN))
    result = h.run()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "ambiguity_scan_unconverged"
    assert result.blocker.retry_eligible is True
    assert result.stage_reached == "stage1_plan"
    details = result.blocker.details
    assert "N=2" in details
    assert "Which store?" in details
    assert "operator_comment" not in details
    assert compute_body_sha(_AUTHORED_BODY) in details
    errored = [p for t, p, _ in stage_events() if t == "stage.errored"]
    assert errored[-1]["stage"] == "s1_ambiguity_scan_complete"
    assert errored[-1]["error_kind"] == "ambiguity_scan_unconverged"
    assert h.entries() == []
    assert len(h.runner.calls) == 3
    assert _book(h).scan_round == 2


def test_a_capped_round_keeps_its_park_when_a_station_write_is_restored(
    harness: Callable[..., Harness],
) -> None:
    """#4397 R7: the round-cap block stands."""
    h = harness()
    _seed(h, LeadingBlock(scan_round=2, last_evaluated=_NONE_FP, applied="none"))
    _snap(h)
    add_stations(
        add_turn(h.runner, BODY, tier="large", **_PARK_TURN),
        reviewer=_writing(h.worktree, station_findings_doc("Plan Reviewer")),
    )
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "ambiguity_scan_unconverged"
    token = f"{PLAN_STATION_WRITE_RESTORED_PREFIX}Plan Reviewer"
    assert result.friction_highlights.count(token) == 1
    assert h.entries() == []


def test_a_capped_round_whose_station_write_is_not_restored_posts_nothing(
    harness: Callable[..., Harness],
) -> None:
    """#4249: the consolidated park checks the advisory run for a guard refusal."""
    h = harness()
    _seed(h, LeadingBlock(scan_round=2, last_evaluated=_NONE_FP, applied="none"))
    _snap(h)
    add_stations(
        add_turn(h.runner, BODY, tier="large", **_PARK_TURN),
        reviewer=_switching(h.worktree, station_findings_doc("Plan Reviewer")),
    )
    result = h.run()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "read_only_role_wrote"
    assert result.blocker.retry_eligible is False
    assert h.entries() == []


def test_a_capped_round_carries_the_station_records(
    harness: Callable[..., Harness],
) -> None:
    """#4246: the consolidated block appends the advisory stations' records."""
    h = harness()
    _seed(h, LeadingBlock(scan_round=2, last_evaluated=_NONE_FP, applied="none"))
    _snap(h)
    add_stations(
        add_turn(h.runner, BODY, tier="large", **_PARK_TURN),
        reviewer=station_findings_doc("Plan Reviewer", severity="MUST_FIX"),
    )
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "ambiguity_scan_unconverged"
    specs = [
        t for t in result.friction_highlights if t.startswith(PLAN_SPEC_FRICTION_PREFIX)
    ]
    assert [t.split(" source=")[0] for t in specs] == [
        f"{PLAN_SPEC_FRICTION_PREFIX}Plan Reviewer",
        f"{PLAN_SPEC_FRICTION_PREFIX}Plan Soundness Reviewer",
    ]
    (downgrade,) = [
        t
        for t in result.friction_highlights
        if t.startswith(PLAN_RULE_DOWNGRADE_FRICTION_PREFIX)
    ]
    assert "reason=missing MUST_FIX->SHOULD_FIX" in downgrade


@pytest.mark.parametrize("recorded", ["c1", "none"], ids=["old-value", "current"])
def test_a_comment_never_resets_the_round(
    harness: Callable[..., Harness], recorded: str
) -> None:
    """Only the body counts, so a value an older cw stored with an id still loads."""
    h = harness()
    stored = f"operator_comment={recorded}|body_sha={compute_body_sha(_AUTHORED_BODY)}"
    _seed(h, LeadingBlock(scan_round=1, last_evaluated=stored, applied="none"))
    _snap(h, (("c2", "new comment", "2026-11-09T00:00:00Z"),))
    add_stations(add_turn(h.runner, BODY, tier="large", **_PARK_TURN))
    h.run()
    book = _book(h)
    assert book.scan_round == 2
    assert book.last_evaluated == _NONE_FP


@pytest.mark.parametrize(
    "old", [None, f"operator_comment=c1|body_sha={'b' * 64}"], ids=["unset", "edited"]
)
def test_a_changed_body_resets_the_round(
    harness: Callable[..., Harness], old: str | None
) -> None:
    h = harness()
    _seed(h, LeadingBlock(scan_round=2, last_evaluated=old, applied="none"))
    _snap(h, (("c2", "new comment", "2026-11-09T00:00:00Z"),))
    add_stations(add_turn(h.runner, BODY, tier="large", **_PARK_TURN))
    result = h.run()
    assert result.status == "ambiguities_pending_resolution"
    book = _book(h)
    assert book.scan_round == 1
    assert book.last_evaluated == _NONE_FP


def test_a_pending_approval_park_never_increments(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    _seed(h, LeadingBlock(scan_round=1, last_evaluated=_NONE_FP, applied="none"))
    _snap(h)
    add_stations(add_turn(h.runner, BODY, tier="large"))
    result = h.run()
    assert result.status == "plan_pending_approval"
    assert _book(h).scan_round == 1


def test_a_capped_round_that_completes_is_untouched(
    harness: Callable[..., Harness],
) -> None:
    small = BODY.replace("large", "small")
    h = harness()
    _seed(h, LeadingBlock(scan_round=2, last_evaluated=_NONE_FP, applied="none"), small)
    _snap(h)
    add_stations(add_turn(h.runner, small))
    result = h.run()
    assert result.status == "stage_complete"


def test_a_blocked_draft_write_settles_without_incrementing(
    harness: Callable[..., Harness],
) -> None:
    small = BODY.replace("large", "small")
    h = harness()
    old = f"operator_comment=c1|body_sha={'b' * 64}"
    _seed(h, LeadingBlock(scan_round=2, last_evaluated=old, applied="none"), small)
    _snap(h)
    add_stations(
        add_turn(h.runner, small),
        soundness=station_findings_doc("Plan Soundness Reviewer", severity="MUST_FIX"),
    )
    result = h.run()
    assert result.status == "blocked"
    book = _book(h)
    assert book.scan_round == 0
    assert book.last_evaluated == _NONE_FP


def test_a_pending_stub_blocks_before_the_cap(harness: Callable[..., Harness]) -> None:
    stubbed = BODY + f"\n## Deferred Premises\n\n- X — {DEFERRED_STUB}\n"
    h = harness()
    _seed(h, LeadingBlock(scan_round=2, last_evaluated=_NONE_FP, applied="none"))
    _snap(h)
    add_stations(add_turn(h.runner, stubbed, tier="large", **_PARK_TURN))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "deferred_stub_unresolved"
    assert result.blocker.retry_eligible is True
    assert DEFERRED_STUB in result.blocker.details
    assert h.entries() == []


# --- delta ordering ------------------------------------------------------------


@freeze_time(_NOW)
def test_a_different_marker_source_revokes_first(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates=_approve())
    _seed(h, LeadingBlock(applied="comment:A"))
    _snap(
        h,
        (
            _marker_comment("A", "2026-11-01T00:00:00Z"),
            _marker_comment("B", "2026-11-02T00:00:00Z"),
        ),
    )
    _revision(h)
    add_stations(add_turn(h.runner, REVISED, tier="large"))
    result = h.run()
    (payload,) = _revoked()
    assert payload["ticket_id"] == TICKET
    assert payload["client"] == _row().client
    assert payload["previous_fingerprint"] == compute_plan_draft_fingerprint(BODY)
    assert payload["resolutions_source"] == "codex_plan_resume"
    assert payload["reason"] == "preflight_resolutions_delta"
    assert {"revoked_at", "initiating_service"} <= payload.keys()
    assert _row().plan_approved_at is None
    assert _row().plan_approved_fingerprint is None
    assert len(_revision_calls(h)) == 1
    assert MARKER in str(_revision_calls(h)[0]["stdin"])
    assert result.status == "plan_pending_approval"
    book = _book(h)
    assert book.revoked is not None
    assert book.revoked.fingerprint == compute_plan_draft_fingerprint(BODY)
    assert book.attempted == ResolutionsAttempt("comment:B", "succeeded")
    assert book.applied == "comment:B"
    assert any(f.startswith("multi-marker: 2") for f in result.friction_highlights)


def _removes_the_draft(h: Harness) -> CodexReply:
    """A revision turn that deletes the draft and still answers."""

    def reply(_argv: list[str], _stdin: str | None) -> CodexAnswer:
        h.draft_path().unlink()
        return revise_turn_result(None)

    return reply


@pytest.mark.parametrize(
    "reply_for",
    [
        lambda _h: revise_turn_result(BODY),
        lambda _h: revise_turn_result(None),
        lambda _h: revise_turn_result(""),
        _removes_the_draft,
    ],
    ids=["unchanged", "untouched", "empty", "removed"],
)
def test_a_resolutions_revision_that_changes_nothing_uses_the_attempt(
    harness: Callable[..., Harness], reply_for: Callable[[Harness], CodexReply]
) -> None:
    """#4601: the draft must change; the source is used up and never retried."""
    h = harness(task_updates={**_approve(), **_rows("use redis")})
    _seed(h, LeadingBlock(applied="none"))
    _snap(h)
    _revision(h, reply_for(h))
    result = h.run()
    assert "Round 1: use redis" in str(_revision_calls(h)[0]["stdin"])
    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    assert "codex_plan_artifact_missing" in result.blocker.details
    assert len(_revoked()) == 1
    assert _book(h).attempted == ResolutionsAttempt(_row_source(), "failed")
    assert h.draft_path().read_text(encoding="utf-8").endswith(BODY)
    redispatch(h)
    again = h.run()
    assert again.blocker is not None
    assert "was already used" in again.blocker.details
    assert len(_revision_calls(h)) == 1
    assert h.plan_calls == []


def test_a_heading_only_revision_repaired_back_uses_the_attempt(
    harness: Callable[..., Harness],
) -> None:
    """The re-emit restores the original draft, so nothing was revised (#4601)."""
    h = harness(task_updates={**_approve(), **_rows("use redis")})
    _seed(h, LeadingBlock(applied="none"))
    _snap(h)
    _revision(h, BODY.replace("## Non-Goals", "## Non-goals"))
    h.runner.add(stdin_contains(REEMIT_HEADER), revise_turn_result(BODY))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    assert "codex_plan_artifact_missing" in result.blocker.details
    assert len(_revoked()) == 1
    assert _book(h).attempted == ResolutionsAttempt(_row_source(), "failed")
    assert h.draft_path().read_text(encoding="utf-8").endswith(BODY)


def test_a_resolutions_revision_over_a_draft_cw_cannot_restore_writes_nothing(
    harness: Callable[..., Harness],
) -> None:
    """#4601: a later checkpoint would be undone by the record's own restore."""
    h = harness(task_updates={**_approve(), **_rows("use redis")})
    _seed(h, LeadingBlock(applied="none"))
    _snap(h)
    _revision(h, revise_turn_result(REVISED, returncode=3))
    with patch("cw.codex_plan._draft_store.rotate_backup", return_value=None):
        result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    record = pre_turn_draft_path("test", TICKET)
    assert str(record) in result.blocker.details
    assert record.exists()
    assert result.plan_draft_fingerprint is None
    assert h.draft_path().read_text(encoding="utf-8") == REVISED
    assert _revoked() == []


@pytest.mark.parametrize("written", [REVISED, None], ids=["wrote", "wrote-nothing"])
@pytest.mark.parametrize("reason", ["plan_missing_context", "plan_draft_unwritable"])
def test_a_resolutions_revision_blocker_releases_the_reservation(
    harness: Callable[..., Harness], reason: str, written: str | None
) -> None:
    """#4601: a turn that could not work has not used the source's one attempt."""
    h = harness(task_updates={**_approve(), **_rows("use redis")})
    _seed(h, LeadingBlock(applied="none"))
    _snap(h)
    _revision(
        h,
        revise_turn_result(
            written, blocker={"reason": reason, "details": "the write failed"}
        ),
    )
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == reason
    assert result.blocker.details == "the write failed"
    assert _book(h).attempted is None
    assert _revoked() == []
    assert h.draft_path().read_text(encoding="utf-8").endswith(BODY)


def test_a_row_delta_with_a_different_fingerprint_revokes_after_revising(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates={**_approve(), **_rows("use redis")})
    _seed(h, LeadingBlock(scan_round=2, last_evaluated=_NONE_FP, applied="none"))
    _snap(h)
    _revision(h)
    add_stations(add_turn(h.runner, REVISED, tier="large", **_PARK_TURN))
    result = h.run()
    (payload,) = _revoked()
    assert payload["previous_fingerprint"] == compute_plan_draft_fingerprint(BODY)
    assert result.status == "ambiguities_pending_resolution"
    book = _book(h)
    assert book.scan_round == 1
    assert book.applied is not None
    assert book.applied.startswith("row:1:")
    assert book.revoked is not None
    assert "revised widget" in str(h.plan_calls[0]["stdin"])


def test_bootstrap_writes_applied_none(harness: Callable[..., Harness]) -> None:
    h = harness()
    _seed(h, LeadingBlock())
    _snap(h)
    add_stations(add_turn(h.runner, BODY, tier="large", **_PARK_TURN))
    h.run()
    assert _book(h).applied == "none"


def test_a_legacy_row_source_is_a_delta(harness: Callable[..., Harness]) -> None:
    h = harness(task_updates=_rows("use redis"))
    _seed(h, LeadingBlock(applied="row:1"))
    _snap(h)
    _revision(h)
    add_stations(add_turn(h.runner, REVISED, tier="large", **_PARK_TURN))
    h.run()
    assert len(_revision_calls(h)) == 1


@freeze_time(_NOW)
@pytest.mark.parametrize(
    ("attempt", "needle"),
    [
        (ResolutionsAttempt("SRC", "started", _LEASE_FUTURE), "active reservation"),
        (ResolutionsAttempt("SRC", "failed"), "already used"),
        (ResolutionsAttempt("SRC", "succeeded"), "already used"),
    ],
    ids=["active", "failed", "succeeded"],
)
def test_a_live_or_used_attempt_blocks_without_a_turn(
    harness: Callable[..., Harness], attempt: ResolutionsAttempt, needle: str
) -> None:
    h = harness(task_updates=_rows("use redis"))
    source = _row_source()
    _seed(h, LeadingBlock(attempted=ResolutionsAttempt(source, *_tail(attempt))))
    _snap(h)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    assert result.blocker.retry_eligible is False
    assert needle in result.blocker.details
    assert h.runner.calls == []


def _row_source() -> str:
    resolution = OperatorResolution(
        text="use redis", recorded_at=_APPROVED_AT, actor="op", round=1
    )
    source = operator_resolutions_source([resolution])
    assert source is not None
    return source


def _tail(attempt: ResolutionsAttempt) -> tuple[str, str | None]:
    return attempt.outcome, attempt.lease_until


@freeze_time(_NOW)
@pytest.mark.parametrize("lease", [_LEASE_PAST, "not-a-time"])
def test_an_expired_lease_is_replaced(
    harness: Callable[..., Harness], lease: str
) -> None:
    h = harness(task_updates=_rows("use redis"))
    _seed(
        h, LeadingBlock(attempted=ResolutionsAttempt(_row_source(), "started", lease))
    )
    _snap(h)
    _revision(h)
    add_stations(add_turn(h.runner, REVISED, tier="large", **_PARK_TURN))
    h.run()
    assert len(_revision_calls(h)) == 1
    assert _book(h).attempted == ResolutionsAttempt(_row_source(), "succeeded")


@pytest.mark.parametrize(
    "reply",
    [
        revise_turn_result(BODY.replace("## Non-Goals", "## Goals")),
        revise_turn_result(BODY.replace("X holds", "X maybe holds")),
        revise_turn_result("<!-- plan-stage-scan-round: 1 -->\n" + BODY),
        revise_turn_result(BODY, returncode=1),
        CodexRunResult(returncode=0, stdout="", stderr="", output_file_content="{}"),
    ],
    ids=["missing-heading", "self-verified-changed", "bookkeeping", "exit", "bad-doc"],
)
def test_a_failed_revision_consumes_the_attempt_and_keeps_the_draft(
    harness: Callable[..., Harness], reply: CodexReply
) -> None:
    h = harness(task_updates={**_approve(), **_rows("use redis")})
    _seed(h, LeadingBlock(applied="none"))
    _snap(h)
    _revision(h, reply)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    assert "failed" in result.blocker.details
    assert h.plan_calls == []
    book = _book(h)
    assert book.attempted == ResolutionsAttempt(_row_source(), "failed")
    assert book.revoked is not None
    assert h.draft_path().read_text(encoding="utf-8").endswith(BODY)
    assert len(_revoked()) == 1


def test_a_failed_revision_turn_keeps_its_post_report(
    harness: Callable[..., Harness],
) -> None:
    """A turn that posted and then exited nonzero still posted (#4601)."""
    h = harness(task_updates={**_approve(), **_rows("use redis")})
    _seed(h, LeadingBlock(applied="none"))
    _snap(h)
    reply = revise_turn_result(
        REVISED,
        returncode=1,
        posted_comment_ids=("IC_revision",),
        post_failure_reason="gh: 502",
    )
    _revision(h, reply)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    assert result.posted_comment_ids == ["IC_revision"]
    assert result.post_failure_reason == "gh: 502"
    assert h.draft_path().read_text(encoding="utf-8").endswith(BODY)


def test_a_body_section_delta_injects_the_section(
    harness: Callable[..., Harness],
) -> None:
    body = f"# Ticket\n\nText\n\n## Answers\nR1: use redis\n{MARKER}\n"
    h = harness()
    _seed(h, LeadingBlock(applied="none"))
    _snap(h, body=body)
    _revision(h)
    add_stations(add_turn(h.runner, REVISED, tier="large", **_PARK_TURN))
    h.run()
    (call,) = _revision_calls(h)
    assert f"## Answers\nR1: use redis\n{MARKER}" in str(call["stdin"])
    applied = _book(h).applied
    assert applied is not None
    assert applied.startswith("body:")


def test_a_failed_non_row_revision_blocks_after_the_revoke(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates=_approve())
    _seed(h, LeadingBlock(applied="none"))
    _snap(h, (_marker_comment("B", "2026-11-02T00:00:00Z"),))
    _revision(h, revise_turn_result("", returncode=2))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    assert len(_revoked()) == 1
    assert _book(h).attempted == ResolutionsAttempt("comment:B", "failed")


def test_a_failed_revision_names_the_codex_message(
    harness: Callable[..., Harness],
) -> None:
    """#4171: a generic failed revision turn's reason carries codex's message."""
    h = harness(task_updates=_approve())
    _seed(h, LeadingBlock(applied="none"))
    _snap(h, (_marker_comment("B", "2026-11-02T00:00:00Z"),))
    _revision(h, CodexRunResult(1, codex_audit_fixture("failed_turn.jsonl"), ""))
    result = h.run()
    assert result.blocker is not None
    assert "the revision turn exited 1: <redacted upstream error>;" in (
        result.blocker.details
    )


_CAPACITY_TURN = CodexRunResult(
    returncode=1,
    stdout=(
        '{"type":"turn.failed","error":{"message":'
        '"Selected model is at capacity. Please try a different model."}}\n'
    ),
    stderr="",
)


def _assert_revision_survives_a_failed_scan(
    h: Harness, source_prefix: str, result: AutoDevResult
) -> LeadingBlock:
    """The scan turn failed after a good revision: the revision is on disk."""
    assert result.blocker is not None
    assert result.blocker.reason == CODEX_MODEL_CAPACITY
    assert result.blocker.retry_eligible is True
    assert h.draft_path().read_text(encoding="utf-8").endswith(REVISED)
    book = _book(h)
    assert book.applied is not None
    assert book.applied.startswith(source_prefix)
    assert book.attempted == ResolutionsAttempt(book.applied, "succeeded")
    assert book.revoked is not None
    assert len(_revision_calls(h)) == 1
    assert len(_revoked()) == 1
    return book


def _assert_second_round_is_not_reserved(h: Harness) -> None:
    again = h.run()
    assert again.blocker is not None
    assert again.blocker.reason == CODEX_MODEL_CAPACITY
    assert "active reservation" not in again.blocker.details
    assert len(_revision_calls(h)) == 1


def test_a_non_row_revision_is_checkpointed_before_a_failing_scan_turn(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates=_approve())
    _seed(h, LeadingBlock(applied="none"))
    _snap(h, (_marker_comment("B", "2026-11-02T00:00:00Z"),))
    _revision(h)
    h.runner.add(stdin_contains(PLAN_TURN), _CAPACITY_TURN)
    result = h.run()
    _assert_revision_survives_a_failed_scan(h, "comment:B", result)
    _assert_second_round_is_not_reserved(h)


def test_a_row_revision_is_checkpointed_before_a_failing_scan_turn(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates={**_approve(), **_rows("use redis")})
    _seed(h, LeadingBlock(scan_round=2, last_evaluated=_NONE_FP, applied="none"))
    _snap(h)
    _revision(h)
    h.runner.add(stdin_contains(PLAN_TURN), _CAPACITY_TURN)
    result = h.run()
    book = _assert_revision_survives_a_failed_scan(h, "row:1:", result)
    assert book.scan_round == 0
    assert book.revoked is not None
    assert book.revoked.fingerprint == compute_plan_draft_fingerprint(BODY)
    _assert_second_round_is_not_reserved(h)


@pytest.mark.parametrize("kind", ["row", "row-unchanged", "non-row"])
def test_a_failed_revision_checkpoint_fails_closed(
    harness: Callable[..., Harness], kind: str
) -> None:
    row = kind != "non-row"
    h = harness(task_updates={**_approve(), **(_rows("use redis") if row else {})})
    _seed(h, LeadingBlock(applied="none"))
    _snap(h, () if row else (_marker_comment("B", "2026-11-02T00:00:00Z"),))
    _revision(h, BODY if kind == "row-unchanged" else REVISED)
    writes: list[str] = []

    def flaky(*args: Any, **kwargs: Any) -> Any:
        writes.append("write")
        if len(writes) > 1:  # the first write is the lease reservation
            message = "ro"
            raise OSError(message)
        return write_plan_draft(*args, **kwargs)

    with patch("cw.codex_plan._resume.write_plan_draft", side_effect=flaky):
        result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    assert "could not be written (OSError)" in result.blocker.details
    assert h.plan_calls == []
    attempt = _book(h).attempted
    assert attempt is not None
    assert attempt.outcome == "started"


@pytest.mark.parametrize("reply", [REVISED, ""], ids=["after-revise", "after-fail"])
def test_a_failing_row_revoke_fails_closed(
    harness: Callable[..., Harness], reply: str
) -> None:
    h = harness(task_updates={**_approve(), **_rows("use redis")})
    _seed(h, LeadingBlock(applied="none"))
    _snap(h)
    _revision(h, reply)
    with patch("cw.codex_plan._resume.revoke_plan_approval", side_effect=CwError("x")):
        result = h.run()
    assert result.blocker is not None
    assert "could not be revoked" in result.blocker.details
    assert h.plan_calls == []


def test_a_capacity_failure_releases_the_reservation(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates=_rows("use redis"))
    _seed(h, LeadingBlock(applied="none"))
    _snap(h)
    _revision(
        h, CodexRunResult(1, codex_audit_fixture("capacity_turn_failed.jsonl"), "")
    )
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == CODEX_MODEL_CAPACITY
    assert result.blocker.retry_eligible is True
    assert result.blocker.details == (
        "the resolutions revision hit a model capacity limit: Selected model is at "
        "capacity. Please try a different model.; the reservation was released"
    )
    assert _book(h).attempted is None


def test_a_usage_limit_releases_the_reservation(
    harness: Callable[..., Harness],
) -> None:
    """#4171: a usage limit takes the release branch, like capacity."""
    h = harness(task_updates=_rows("use redis"))
    _seed(h, LeadingBlock(applied="none"))
    _snap(h)
    _revision(h, usage_limit_result())
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_usage_limit"
    assert result.blocker.retry_eligible is True
    assert result.blocker.details == (
        f"the resolutions revision hit a codex usage limit: {USAGE_LIMIT_MESSAGE}; "
        "the reservation was released"
    )
    assert _book(h).attempted is None


def test_a_launch_refused_revision_releases_the_reservation(
    harness: Callable[..., Harness],
) -> None:
    """#4171: an exit outcome takes the release branch and returns the exit."""
    h = harness(task_updates=_rows("use redis"))
    _seed(h, LeadingBlock(applied="none"))
    _snap(h)

    def _refused(run: _Run, *_args: object, **_kwargs: object) -> RevisionOutcome:
        exit_ = run.blocked(STAGE_PLAN_GENERATED, "codex_error", "argv refused")
        return RevisionOutcome(None, "the revision turn could not launch", exit=exit_)

    with patch("cw.codex_plan._resume.revise_plan", side_effect=_refused):
        result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_error"
    assert result.blocker.details == "argv refused"
    assert _book(h).attempted is None


@pytest.mark.parametrize(
    "error",
    [
        CwError("nope"),
        LockTimeoutError(
            "busy", lock_name="dev_queue", lock_path=Path("/x.lock"), waited_s=1.0
        ),
    ],
)
def test_a_failing_revoke_fails_closed(
    harness: Callable[..., Harness], error: Exception
) -> None:
    h = harness(task_updates=_approve())
    _seed(h, LeadingBlock(applied="none"))
    _snap(h, (_marker_comment("B", "2026-11-02T00:00:00Z"),))
    with patch("cw.codex_plan._resume.revoke_plan_approval", side_effect=error):
        result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    assert "could not be revoked" in result.blocker.details
    assert h.runner.calls == []


def test_an_unwritable_lease_fails_closed(harness: Callable[..., Harness]) -> None:
    h = harness(task_updates=_rows("use redis"))
    _seed(h, LeadingBlock(applied="none"))
    _snap(h)
    with patch("cw.codex_plan._resume.write_plan_draft", side_effect=OSError("ro")):
        result = h.run()
    assert result.blocker is not None
    assert "could not be written (OSError)" in result.blocker.details
    assert h.runner.calls == []


# --- revocation requires positive evidence (R8) ----------------------------------


def test_an_absent_applied_source_parks_without_revoking(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates=_approve())
    _seed(h, LeadingBlock(last_evaluated=_NONE_FP, applied="comment:A"))
    before = h.draft_path().read_text(encoding="utf-8")
    _snap(h, (("x", "plain operator comment", "2026-11-01T00:00:00Z"),))
    _assert_parked_unobserved(h, h.run(), "comment:A", before)


@pytest.mark.parametrize(
    "comments",
    [
        (("x", "plain", "2026-11-01T00:00:00Z"),),
        (("A", f"Answers\n{MARKER}\n{AGENT_COMMENT_MARKER}", "2026-11-01T00:00:00Z"),),
        (_marker_comment("B", "2026-10-01T00:00:00Z"),),
        (_marker_comment("B", "2026-11-05T00:00:00Z"),),
        (),
    ],
    ids=["omitted", "agent-authored", "older-B", "survivor-B", "no-comments"],
)
def test_a_partial_snapshot_parks_without_revoking(
    harness: Callable[..., Harness], comments: tuple[tuple[str, str, str], ...]
) -> None:
    h = harness(task_updates=_approve())
    _seed(h, LeadingBlock(applied="comment:A"))
    before = h.draft_path().read_text(encoding="utf-8")
    _snap(h, comments)
    _assert_parked_unobserved(h, h.run(), "comment:A", before)


def test_a_failed_snapshot_read_parks_an_applied_comment(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates=_approve())
    _seed(h, LeadingBlock(applied="comment:A"))
    before = h.draft_path().read_text(encoding="utf-8")
    _assert_parked_unobserved(h, h.run(), "comment:A", before)


def test_a_stale_stored_snapshot_is_never_read_on_github(
    harness: Callable[..., Harness],
) -> None:
    stored = make_snapshot_from([], ticket_id=TICKET, client="test")
    h = harness(task_updates={**_approve(), "snapshot_digest": write_snapshot(stored)})
    _seed(h, LeadingBlock(applied="none"))
    add_stations(add_turn(h.runner, BODY, tier="large"))
    h.run()
    assert len(h.plan_calls) == 1
    assert not [p for _, p, _ in stage_events() if "skipped" in p.get("stage", "")]


_FROM_GITHUB = "cw.codex_plan._turn_io.record_snapshot_from_github"


def test_record_ticket_snapshot_returns_the_fresh_snapshot(tmp_path: Path) -> None:
    snapshot = make_snapshot_from([])
    record = type("R", (), {"snapshot": snapshot})()
    with patch(
        "cw.codex_plan._turn_io.record_snapshot_from_github", return_value=record
    ):
        assert record_ticket_snapshot("42", "c", tmp_path) is snapshot
    for error in (CwError("x"), OSError("y")):
        with patch(
            "cw.codex_plan._turn_io.record_snapshot_from_github", side_effect=error
        ):
            assert record_ticket_snapshot("42", "c", tmp_path) is None


def test_the_row_route_unblocks_an_unobserved_park(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates=_rows("use redis"))
    _seed(h, LeadingBlock(applied="comment:A"))
    _snap(h)
    _revision(h)
    add_stations(add_turn(h.runner, REVISED, tier="large", **_PARK_TURN))
    h.run()
    assert _book(h).applied == _row_source()


# --- unit-level resume_gate --------------------------------------------------------


_MCP = SnapshotContext(operator_ids=("operator",), holds_claims=False)
_MCP_NO_IDS = SnapshotContext(holds_claims=False)
_HOLDS = SnapshotContext(operator_ids=("operator",), holds_claims=True)


def _unit_run(tmp_path: Path, block: LeadingBlock) -> _Run:
    return _Run(
        runner=ScriptedCodexRunner(),
        task=make_task(ticket_id=TICKET).model_copy(update=_approve()),
        client=codex_tracker_client(tmp_path),
        worktree=tmp_path,
        sid="sess-u",
        sess_name="u",
        model=None,
        reasoning_effort=None,
        book=RoundBook(block),
    )


def _resume_draft() -> ResumeDraft:
    return ResumeDraft(
        text=BODY,
        leading="",
        body=BODY,
        fingerprint=compute_plan_draft_fingerprint(BODY),
    )


def _assert_waits_for_the_turn(run: _Run, state: TrackerState) -> None:
    """Off GitHub the gate lets the turn run; the park is due after it (#4601)."""
    out = resume_gate(run, _McpTarget(server="tracker"), _resume_draft(), state)
    assert not isinstance(out, _Exit)
    park = source_park(run, state)
    assert park is not None
    blocker = park().result.blocker
    assert blocker is not None
    assert blocker.reason == "agent_block"
    assert blocker.retry_eligible is True


@pytest.mark.parametrize(
    ("comment", "ctx"),
    [
        (make_comment("A", body=f"x\n{MARKER}", author_conflict=True), _MCP),
        (make_comment("A", body="x"), _MCP),
        (make_comment("A", body=f"x\n{MARKER}"), SnapshotContext()),
    ],
    ids=["author-conflict", "marker-gone", "unconfigured"],
)
def test_an_unbound_applied_comment_parks_after_the_turn_off_github(
    tmp_path: Path, comment: Any, ctx: SnapshotContext
) -> None:
    run = _unit_run(tmp_path, LeadingBlock(applied="comment:A"))
    state = tracker_state(make_snapshot_from([comment]), ctx, run.task)
    _assert_waits_for_the_turn(run, state)


@pytest.mark.parametrize("ctx", [_MCP, _MCP_NO_IDS])
def test_an_unobserved_applied_body_parks_after_the_turn_off_github(
    tmp_path: Path, ctx: SnapshotContext
) -> None:
    run = _unit_run(tmp_path, LeadingBlock(applied="body:" + "a" * 64))
    snapshot = make_snapshot_from([make_comment("B", body=f"x\n{MARKER}")])
    _assert_waits_for_the_turn(run, tracker_state(snapshot, ctx, run.task))


def test_with_no_snapshot_an_applied_comment_parks_after_the_turn_off_github(
    tmp_path: Path,
) -> None:
    run = _unit_run(tmp_path, LeadingBlock(applied="comment:A"))
    _assert_waits_for_the_turn(run, tracker_state(None, _MCP, run.task))


@pytest.mark.parametrize(
    ("applied", "rows"),
    [(None, ()), ("none", ()), ("comment:A", ()), ("comment:gone", ("use redis",))],
    ids=["bootstrap", "none", "observed", "row-is-current"],
)
def test_no_source_park_is_due(
    tmp_path: Path, applied: str | None, rows: tuple[str, ...]
) -> None:
    run = _unit_run(tmp_path, LeadingBlock(applied=applied))
    task = run.task.model_copy(update=_rows(*rows))
    comment = make_comment("A", body=f"x\n{MARKER}")
    state = tracker_state(make_snapshot_from([comment]), _MCP, task)
    assert source_park(run, state) is None


@pytest.mark.parametrize(
    ("applied", "claims", "newer", "body", "parks"),
    [
        ("comment:IC_A", (_URL_CLAIM,), True, "", True),
        ("comment:IC_A", (_URL_CLAIM,), False, "", False),
        ("comment:IC_A", ("IC_A", _URL_CLAIM), True, "", False),
        ("none", (_URL_CLAIM,), True, f"## Answers\nx\n{MARKER}", False),
        ("none", ("IC_B",), True, "", False),
    ],
    ids=["newer", "applied-is-newest", "applied-claimed", "body-binds", "not-held"],
)
def test_a_source_park_over_a_hold_needs_a_newer_marker(
    tmp_path: Path,
    applied: str,
    claims: tuple[str, ...],
    newer: bool,
    body: str,
    parks: bool,
) -> None:
    run = _unit_run(tmp_path, LeadingBlock(applied=applied))
    task = run.task.model_copy(update={"posted_comments": _claims(*claims)})
    run = replace(run, task=task)
    comments = [make_comment("IC_A", body=f"x\n{MARKER}", created_at=_OLD)]
    if newer:
        comments.append(make_comment("IC_B", body=f"y\n{MARKER}", created_at=_NEW))
    if claims == ("IC_B",):
        comments = comments[1:]
    snapshot = make_snapshot_from(comments, body=body)
    state = tracker_state(snapshot, _HOLDS, task)
    assert (source_park(run, state) is not None) is parks


@pytest.mark.parametrize("ctx", [_MCP, _MCP_NO_IDS], ids=["other-ids", "no-ids"])
def test_an_observed_applied_comment_with_no_change_takes_the_fast_path(
    tmp_path: Path, ctx: SnapshotContext
) -> None:
    """Any commenter's resolutions stay applied on a declared non-GitHub tracker."""
    run = _unit_run(tmp_path, LeadingBlock(applied="comment:A"))
    comment = make_comment("A", body=f"x\n{MARKER}", author_id="someone")
    state = tracker_state(make_snapshot_from([comment]), ctx, run.task)
    out = resume_gate(run, _McpTarget(server="tracker"), _resume_draft(), state)
    assert not isinstance(out, _Exit)
    assert out.fast_path


@pytest.mark.parametrize("applied", [None, "none", "row:1:" + "a" * 64])
def test_a_current_source_of_none_is_no_delta(
    tmp_path: Path, applied: str | None
) -> None:
    run = _unit_run(tmp_path, LeadingBlock(applied=applied))
    state = tracker_state(make_snapshot_from([]), _MCP, run.task)
    out = resume_gate(run, _McpTarget(server="tracker"), _resume_draft(), state)
    assert not isinstance(out, _Exit)
    assert out.fast_path
    assert not out.row_delta


# --- off GitHub the turn runs first (#4601) ------------------------------------------


def _off_github(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    applied: str | None = "none",
    comments: tuple[SnapshotComment, ...] | None = (),
    tracker: str = TRACKER_LINEAR,
    approval: dict[str, object] | None = None,
    **updates: object,
) -> Harness:
    """An approved draft resumed on an MCP tracker, over a stored snapshot.

    ``None`` for *comments* stores no snapshot at all.
    """
    task: dict[str, object] = {**(_approve() if approval is None else approval)}
    task.update(updates)
    if comments is not None:
        stored = make_snapshot_from(
            list(comments), ticket_id=TICKET, client="test", body=_AUTHORED_BODY
        )
        task["snapshot_digest"] = write_snapshot(stored)
    h = harness(task_updates=task)
    _other_tracker(
        h, tmp_path, monkeypatch, servers={"codex": "linear"}, tracker=tracker
    )
    _seed(h, LeadingBlock(applied=applied))
    return h


def _off_github_turn(
    h: Harness,
    plan: str = BODY,
    *,
    submits: tuple[SnapshotComment, ...] | None = None,
    settlements: tuple[dict[str, str], ...] = (),
    posted: tuple[str, ...] = (),
    **sentinel: Any,
) -> None:
    """The scan turn; *submits* is the ticket it leaves for cw to record."""
    answer = plan_turn_result(
        plan,
        plan_sentinel(tier="large", ticket_id=TICKET, **sentinel),
        settlements=settlements,
        posted_comment_ids=posted,
    )

    def reply(_argv: list[str], _stdin: str | None) -> CodexAnswer:
        if submits is not None:
            document = StdinDocument.model_validate(
                {
                    "ticket_url": None,
                    "title": "T",
                    "body": _AUTHORED_BODY,
                    "comments": [
                        c.model_dump(include=set(StdinComment.model_fields))
                        for c in submits
                    ],
                }
            )
            append_pending(
                h.worktree,
                client="test",
                ticket_id=TICKET,
                session_id=None,
                document=document,
            )
        return answer

    h.runner.add(stdin_contains(PLAN_TURN), reply)


_ASKS_APPROVAL: list[dict[str, Any]] = [
    {
        "status": "plan_pending_approval",
        "next_actions": ["user_approve_plan"],
    },
    {
        "status": "review_pending_approval",
        "next_actions": ["user_approve_plan"],
        "health": {
            "lowest_agent_confidence": "HIGH",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "PROCEED",
            "downgrade_applied": True,
            "fix_loop_escalated": False,
        },
    },
]
_ASK_IDS = ["plan-pending", "review-pending"]


@pytest.mark.parametrize("reported", [{}, *_ASKS_APPROVAL], ids=["complete", *_ASK_IDS])
def test_an_approved_unchanged_draft_completes_after_a_turn_off_github(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reported: dict[str, Any],
) -> None:
    h = _off_github(harness, tmp_path, monkeypatch)
    _off_github_turn(h, **reported)
    add_stations(h.runner)
    result = h.run()
    assert len(h.plan_calls) == 1
    assert result.status == "stage_complete"
    assert result.next_actions == []
    assert result.health.downgrade_applied is False
    assert result.plan_draft_fingerprint == compute_plan_draft_fingerprint(BODY)
    completed = APPROVED_DRAFT_COMPLETED in result.friction_highlights
    assert completed is bool(reported)
    assert _row().plan_approved_at is not None


@pytest.mark.parametrize("reported", _ASKS_APPROVAL, ids=_ASK_IDS)
def test_an_approved_draft_the_turn_changed_parks_again_off_github(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reported: dict[str, Any],
) -> None:
    h = _off_github(harness, tmp_path, monkeypatch)
    _off_github_turn(h, REVISED, **reported)
    add_stations(h.runner)
    result = h.run()
    assert result.status == "plan_pending_approval"
    assert any(
        f.startswith("plan_approval_fingerprint_mismatch: ")
        for f in result.friction_highlights
    )
    assert result.plan_draft_fingerprint == compute_plan_draft_fingerprint(REVISED)


@pytest.mark.parametrize(
    "approval",
    [{}, {"plan_approved_at": _APPROVED_AT, "plan_approved_fingerprint": "c" * 64}],
    ids=["no-approval", "another-plan"],
)
def test_an_unapproved_draft_gets_no_approval_reading_off_github(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    approval: dict[str, object],
) -> None:
    h = _off_github(harness, tmp_path, monkeypatch, approval=approval)
    _off_github_turn(h, **_ASKS_APPROVAL[1])
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "validation_failed"


def test_an_unapproved_draft_still_asks_for_approval_off_github(
    harness: Callable[..., Harness], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = _off_github(harness, tmp_path, monkeypatch, approval={})
    _off_github_turn(h, **_ASKS_APPROVAL[0])
    add_stations(h.runner)
    result = h.run()
    assert result.status == "plan_pending_approval"
    assert APPROVED_DRAFT_COMPLETED not in result.friction_highlights


def test_a_fresh_scan_is_not_parked_over_the_hold_off_github(
    harness: Callable[..., Harness], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There is no draft and no approval for a source park to protect."""
    h = _off_github(
        harness,
        tmp_path,
        monkeypatch,
        tracker="",
        comments=(make_comment("B", body=f"y\n{MARKER}", created_at=_NEW),),
        approval={},
        posted_comments=_claims(_URL_CLAIM),
    )
    h.draft_path().unlink()
    _off_github_turn(h, **_ASKS_APPROVAL[0])
    add_stations(h.runner)
    assert h.run().status == "plan_pending_approval"


@pytest.mark.parametrize("approval", [{}, _approve()], ids=["unapproved", "approved"])
def test_github_never_reads_a_review_status_as_an_approval_request(
    harness: Callable[..., Harness], approval: dict[str, object]
) -> None:
    """With no snapshot GitHub scans an approved draft too, and reads it as today."""
    h = harness(task_updates=approval)
    _seed(h, LeadingBlock(applied="none"))
    _snap(h)
    add_turn(h.runner, BODY, tier="large", **_ASKS_APPROVAL[1])
    with patch(_FROM_GITHUB, side_effect=CwError("no snapshot")):
        result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "validation_failed"


def _assert_parked_after_the_turn(h: Harness, before: str, *named: str) -> None:
    result = h.run()
    assert len(h.plan_calls) == 1
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    assert result.blocker.retry_eligible is True
    assert "approval stands" in result.blocker.details
    for text in named:
        assert text in result.blocker.details
    assert result.posted_comment_ids == ["own-post"]
    assert _revoked() == []
    assert _row().plan_approved_fingerprint is not None
    assert h.draft_path().read_text(encoding="utf-8") == before
    assert result.plan_draft_fingerprint == compute_plan_draft_fingerprint(before)


@pytest.mark.parametrize("comments", [(), None], ids=["not-shown", "no-snapshot"])
def test_an_unobserved_applied_source_parks_after_the_turn_off_github(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    comments: tuple[SnapshotComment, ...] | None,
) -> None:
    """The pre-turn draft is back, so the approval still names what is on disk."""
    h = _off_github(
        harness, tmp_path, monkeypatch, applied="comment:A", comments=comments
    )
    before = h.draft_path().read_text(encoding="utf-8")
    _off_github_turn(h, REVISED, posted=("own-post",))
    _assert_parked_after_the_turn(h, before, "comment:A")


def test_a_source_park_over_a_draft_cw_cannot_back_up_blocks_off_github(
    harness: Callable[..., Harness], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4601: no park over a draft that is still the turn's, and its bytes stay."""
    h = _off_github(harness, tmp_path, monkeypatch, applied="comment:A", comments=())
    _off_github_turn(h, REVISED, posted=("own-post",))
    with patch("cw.codex_plan._draft_store.rotate_backup", return_value=None):
        result = h.run()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    record = pre_turn_draft_path("test", TICKET)
    assert str(record) in result.blocker.details
    assert record.exists()
    assert result.plan_draft_fingerprint is None
    assert [
        t for t in result.friction_highlights if t.startswith(DRAFT_NOT_RESTORED_PREFIX)
    ]
    assert h.draft_path().read_text(encoding="utf-8").endswith(REVISED)
    assert _revoked() == []


def test_a_source_the_turn_reads_again_does_not_park_off_github(
    harness: Callable[..., Harness], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = _off_github(harness, tmp_path, monkeypatch, applied="comment:A")
    _off_github_turn(h, submits=(make_comment("A", body=f"x\n{MARKER}"),))
    add_stations(h.runner)
    result = h.run()
    assert result.status == "stage_complete"
    assert SNAPSHOT_NOT_REFRESHED not in result.friction_highlights


def test_a_held_newer_marker_parks_after_the_turn_off_github(
    harness: Callable[..., Harness], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tickets binding with no declared tracker system reads by MCP and holds."""
    h = _off_github(
        harness,
        tmp_path,
        monkeypatch,
        tracker="",
        applied="comment:A",
        comments=(
            make_comment("A", body=f"x\n{MARKER}", created_at=_OLD),
            make_comment("B", body=f"y\n{MARKER}", created_at=_NEW),
        ),
        posted_comments=_claims(_URL_CLAIM),
    )
    before = h.draft_path().read_text(encoding="utf-8")
    _off_github_turn(h, REVISED, posted=("own-post",))
    _assert_parked_after_the_turn(h, before, "comment B", _URL_CLAIM)


@freeze_time(_NOW)
@pytest.mark.parametrize("posted", [(), (_URL_POST,)], ids=["no-id", "url"])
def test_the_turns_own_park_does_not_move_the_answered_one_off_github(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    posted: tuple[str, ...],
) -> None:
    answered = (
        make_comment("p1", body=_PARK_BODY, created_at=_OLD, agent_authored=True),
        make_comment("c9", body=f"1: use redis\n{MARKER}", created_at=_NEW),
    )
    own = make_comment(
        "p2",
        body=_PARK_BODY.replace("Which store?", "Which queue?"),
        created_at="2026-11-10T12:01:00Z",
        agent_authored=True,
    )
    h = _off_github(
        harness, tmp_path, monkeypatch, applied="comment:c9", comments=answered
    )
    claim = {"item_id": "A1", "token": "ADOPTED", "source": "c9"}
    _off_github_turn(
        h, submits=(*answered, own), settlements=(claim,), posted=posted, **_PARK_TURN
    )
    add_stations(h.runner)
    result = h.run()
    assert _book(h).settled == ("A1: ADOPTED",)
    assert SNAPSHOT_NOT_REFRESHED not in result.friction_highlights


def test_a_turn_that_submits_no_snapshot_is_friction_off_github(
    harness: Callable[..., Harness], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = _off_github(harness, tmp_path, monkeypatch)
    _off_github_turn(h)
    add_stations(h.runner)
    assert SNAPSHOT_NOT_REFRESHED in h.run().friction_highlights


# --- settlement rounds ---------------------------------------------------------------


def _settling_turn(h: Harness, settlements: list[dict[str, str]]) -> None:
    sentinel = plan_sentinel(tier="large", ticket_id=TICKET, **_PARK_TURN)
    h.runner.add(
        stdin_contains(PLAN_TURN),
        plan_turn_result(BODY, sentinel, settlements=settlements),
    )


def _settle_setup(h: Harness, round_: int = 0) -> None:
    _seed(h, LeadingBlock(scan_round=round_, last_evaluated=None, applied="comment:c9"))
    _snap(
        h,
        (
            ("p1", _PARK_BODY, "2026-11-01T00:00:00Z"),
            ("c9", f"1: use redis\n{MARKER}", "2026-11-02T00:00:00Z"),
        ),
    )


def test_an_accepted_settlement_writes_its_line_and_stamps_the_evidence(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    _settle_setup(h)
    _settling_turn(h, [{"item_id": "A1", "token": "ADOPTED", "source": "c9"}])
    add_stations(h.runner)
    result = h.run()
    assert result.status == "ambiguities_pending_resolution"
    lines = h.draft_path().read_text(encoding="utf-8").splitlines()
    settled = lines.index("<!-- plan-stage-settled: A1: ADOPTED -->")
    applied = lines.index("<!-- plan-stage-resolutions-applied: source=comment:c9 -->")
    assert settled < applied
    assert (
        "plan-stage item settled: A1 → ADOPTED — round 1" in result.friction_highlights
    )
    assert result.resolution_consumed is True
    assert result.resolution_evidence == {"comment_id": "c9", "items": ["A1"]}
    assert "park ordinal: 1" in str(h.plan_calls[0]["stdin"])


def test_an_answer_posted_during_the_turn_can_settle_its_item(
    harness: Callable[..., Harness],
) -> None:
    """#4601: the turn reads the ticket itself, so it may read a newer answer."""
    h = harness()
    _settle_setup(h)
    claim = {"item_id": "A2", "token": "ADOPTED", "source": "c10"}
    sentinel = plan_sentinel(tier="large", ticket_id=TICKET, **_PARK_TURN)

    def reply(_argv: list[str], _stdin: str | None) -> CodexAnswer:
        _snap(
            h,
            (
                ("p1", _PARK_BODY, "2026-11-01T00:00:00Z"),
                ("c9", f"1: use redis\n{MARKER}", "2026-11-02T00:00:00Z"),
                ("c10", f"2: use redis\n{MARKER}", "2026-11-03T00:00:00Z"),
            ),
        )
        return plan_turn_result(BODY, sentinel, settlements=[claim])

    h.runner.add(stdin_contains(PLAN_TURN), reply)
    add_stations(h.runner)
    h.run()
    assert _book(h).settled == ("A2: ADOPTED",)


def test_cw_fetches_no_ticket_text_when_it_has_a_snapshot(
    harness: Callable[..., Harness],
) -> None:
    """The turn reads the ticket; cw's own prefetch is for a missing snapshot."""
    h = harness()
    _settle_setup(h)
    _settling_turn(h, [])
    add_stations(h.runner)
    h.run()
    assert h.plan_calls
    assert not [argv for argv in h.gh.argvs() if argv[-2:] == ["--json", "body"]]


def test_a_rejected_settlement_writes_nothing(harness: Callable[..., Harness]) -> None:
    h = harness()
    _settle_setup(h)
    _settling_turn(h, [{"item_id": "A9", "token": "ADOPTED", "source": "c9"}])
    add_stations(h.runner)
    result = h.run()
    assert _book(h).settled == ()
    assert result.resolution_consumed is False
    assert any(
        f.startswith("plan-stage settlements unmappable: 1")
        for f in result.friction_highlights
    )


def test_a_settling_round_that_hits_the_cap_is_not_consumed(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    _seed(h, LeadingBlock(scan_round=2, last_evaluated=_NONE_FP, applied="none"))
    h.gh.reply(
        *_VIEW,
        stdout=json.dumps(
            json.loads(
                issue_envelope_json((("p1", _PARK_BODY, "2026-11-01T00:00:00Z"),))
            )
        ),
    )
    _settling_turn(h, [{"item_id": "A1", "token": "ADOPTED", "source": "row:1"}])
    add_stations(h.runner)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "ambiguity_scan_unconverged"
    assert result.resolution_consumed is False


def test_a_row_sourced_settlement_stamps_the_row_round(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates=_rows("use redis"))
    _seed(h, LeadingBlock(applied=_row_source()))
    _snap(h, (("p1", _PARK_BODY, "2026-11-01T00:00:00Z"),))
    _settling_turn(h, [{"item_id": "A2", "token": "ADOPTED", "source": "row:1"}])
    add_stations(h.runner)
    result = h.run()
    assert result.resolution_evidence == {"comment_id": "row:1", "items": ["A2"]}


# --- reported comments (#4598) -------------------------------------------------


def _claims(*ids: str) -> list[ClaimedComment]:
    return [
        ClaimedComment(comment_id=i, session_id="s-0", stage=Stage.PLAN) for i in ids
    ]


def _approved_from(
    harness: Callable[..., Harness],
    applied: str,
    comments: tuple[tuple[str, str, str], ...],
    *claims: str,
) -> Harness:
    """An approved draft revised from *applied*, resumed over *comments*."""
    h = harness(task_updates={**_approve(), "posted_comments": _claims(*claims)})
    _seed(h, LeadingBlock(applied=applied))
    _snap(h, comments)
    return h


def _assert_revoked_without_revision(h: Harness) -> None:
    assert len(_revoked()) == 1
    assert _row().plan_approved_at is None
    assert _revision_calls(h) == []
    assert _book(h).applied == "none"


@freeze_time(_NOW)
def test_applied_source_later_claimed_revokes_without_revision(
    harness: Callable[..., Harness],
) -> None:
    h = _approved_from(
        harness, "comment:IC_A", (_marker_comment("IC_A", _OLD),), "IC_A"
    )
    add_stations(add_turn(h.runner, BODY, tier="large"))
    h.run()
    _assert_revoked_without_revision(h)
    assert len(h.plan_calls) == 1


@freeze_time(_NOW)
def test_older_marker_after_claimed_applied_source_is_revised_from(
    harness: Callable[..., Harness],
) -> None:
    """The operator's own older resolutions are current again."""
    comments = (_marker_comment("IC_A", _OLD), _marker_comment("IC_B", _NEW))
    h = _approved_from(harness, "comment:IC_B", comments, "IC_B")
    _revision(h)
    add_stations(add_turn(h.runner, REVISED, tier="large"))
    h.run()
    assert len(_revoked()) == 1
    assert len(_revision_calls(h)) == 1
    assert _book(h).applied == "comment:IC_A"


@freeze_time(_NOW)
def test_hold_parks_on_new_marker_without_revoking(
    harness: Callable[..., Harness],
) -> None:
    comments = (_marker_comment("IC_A", _OLD), _marker_comment("IC_B", _NEW))
    h = _approved_from(harness, "comment:IC_A", comments, _URL_CLAIM)
    before = h.draft_path().read_text(encoding="utf-8")
    result = h.run()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.retry_eligible is True
    assert "IC_B" in result.blocker.details
    assert _URL_CLAIM in result.blocker.details
    assert any("approval left standing" in f for f in result.friction_highlights)
    assert h.runner.calls == []
    assert _revoked() == []
    assert _row().plan_approved_at is not None
    assert h.draft_path().read_text(encoding="utf-8") == before


@freeze_time(_NOW)
def test_hold_keeps_already_applied_source(harness: Callable[..., Harness]) -> None:
    h = _approved_from(
        harness, "comment:IC_A", (_marker_comment("IC_A", _OLD),), _URL_CLAIM
    )
    add_stations(h.runner)
    result = h.run()
    assert result.status == "stage_complete"
    assert h.plan_calls == []
    assert _revision_calls(h) == []
    assert _revoked() == []


@freeze_time(_NOW)
@pytest.mark.parametrize("newer", [False, True], ids=["alone", "newer-marker"])
def test_claimed_applied_source_revokes_despite_unresolved_claim(
    harness: Callable[..., Harness], newer: bool
) -> None:
    """A further claim must never skip a revocation."""
    comments: tuple[tuple[str, str, str], ...] = (_marker_comment("IC_A", _OLD),)
    if newer:
        comments += (_marker_comment("IC_B", _NEW),)
    h = _approved_from(harness, "comment:IC_A", comments, "IC_A", _URL_CLAIM)
    add_stations(add_turn(h.runner, BODY, tier="large"))
    result = h.run()
    _assert_revoked_without_revision(h)
    assert not any("approval left standing" in f for f in result.friction_highlights)


def test_a_failed_claimed_source_checkpoint_fails_closed(
    harness: Callable[..., Harness],
) -> None:
    h = _approved_from(
        harness, "comment:IC_A", (_marker_comment("IC_A", _OLD),), "IC_A"
    )
    with patch(
        "cw.codex_plan._resume.write_plan_draft", side_effect=OSError("disk full")
    ):
        result = h.run()
    assert result.status == "blocked"
    assert h.runner.calls == []


def test_a_failed_claimed_source_revoke_fails_closed(
    harness: Callable[..., Harness],
) -> None:
    h = _approved_from(
        harness, "comment:IC_A", (_marker_comment("IC_A", _OLD),), "IC_A"
    )
    with patch(
        "cw.codex_plan._resume.revoke_plan_approval",
        side_effect=CwError("busy"),
    ):
        result = h.run()
    assert result.status == "blocked"
    assert h.runner.calls == []
    assert _row().plan_approved_at is not None


@freeze_time(_NOW)
def test_hold_records_no_applied_source_for_a_first_resume(
    harness: Callable[..., Harness],
) -> None:
    """With no marker comment to judge, a legacy draft bootstraps as usual."""
    h = harness(task_updates={"posted_comments": _claims(_URL_CLAIM)})
    _seed(h, LeadingBlock())
    _snap(h)
    add_stations(add_turn(h.runner, BODY, tier="large", **_PARK_TURN))
    h.run()
    assert _book(h).applied == "none"
    assert _revision_calls(h) == []


# --- the row beside the ticket's own resolutions (RFC 0028 C1a, #4653) ----------

_BODY_SECTION = f"# Ticket\n\n## Answers\nR1: use redis\n{MARKER}\n"
_LOOKUP_HINT = "the lookup may have failed"


@freeze_time(_NOW)
def test_a_row_delta_revises_from_the_row_and_the_hardening(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates=_rows("use redis"))
    _seed(h, LeadingBlock(applied="none"))
    _snap(h, (_marker_comment("IC_A", _OLD),))
    _revision(h)
    add_stations(add_turn(h.runner, REVISED, tier="large", **_PARK_TURN))
    h.run()
    (call,) = _revision_calls(h)
    stdin = str(call["stdin"])
    assert stdin.index("R1: use redis") < stdin.index("win point by point")
    assert stdin.index("win point by point") < stdin.index("- Round 1: use redis")
    assert _book(h).applied == _row_source()


@freeze_time("2026-11-20 12:00:00")
@pytest.mark.parametrize(
    ("created", "stale"),
    [("2026-11-11T00:00:00Z", True), ("2026-11-01T00:00:00Z", False)],
    ids=["newer", "older"],
)
def test_a_hardening_comment_newer_than_the_row_approval_is_named(
    harness: Callable[..., Harness], created: str, stale: bool
) -> None:
    h = harness(task_updates={**_approve(), **_rows("use redis")})
    _seed(h, LeadingBlock(applied=_row_source()))
    _snap(h, (_marker_comment("IC_A", created),))
    add_stations(h.runner)
    result = h.run()
    assert _revision_calls(h) == []
    line = (
        "hardening-newer-than-approval: comment IC_A may not be in the approved "
        "plan; record it with cw dev-queue resolve"
    )
    assert (line in result.friction_highlights) is stale


@freeze_time("2026-11-20 12:00:00")
@pytest.mark.parametrize("applied", [None, "none", "comment:IC_A"])
def test_a_hardening_comment_newer_than_the_approval_changes_nothing(
    harness: Callable[..., Harness], applied: str | None
) -> None:
    """No comment regresses an approval: it is named, never applied (#4654)."""
    comments = (
        _marker_comment("IC_A", _OLD),
        _marker_comment("IC_B", "2026-11-11T00:00:00Z"),
    )
    h = harness(task_updates=_approve())
    _seed(h, LeadingBlock(applied=applied))
    _snap(h, comments)
    add_stations(h.runner)
    result = h.run()
    assert result.status == "stage_complete"
    assert h.plan_calls == []
    assert _revision_calls(h) == []
    assert _revoked() == []
    assert _row().plan_approved_at is not None
    assert (
        "hardening-newer-than-approval: comment IC_B may not be in the approved "
        "plan; record it with cw dev-queue resolve"
    ) in result.friction_highlights


@freeze_time("2026-11-20 12:00:00")
@pytest.mark.parametrize(
    "created", ["2026-11-10T00:00:00Z", "not-a-time"], ids=["same-instant", "no-time"]
)
def test_a_resolutions_comment_not_shown_newer_is_still_a_delta(
    harness: Callable[..., Harness], created: str
) -> None:
    """The approval may be older than what the comment says, so it is revised."""
    h = _approved_from(harness, "none", (_marker_comment("IC_A", created),))
    _revision(h)
    add_stations(add_turn(h.runner, REVISED, tier="large"))
    h.run()
    assert len(_revoked()) == 1
    assert len(_revision_calls(h)) == 1


@freeze_time("2026-11-20 12:00:00")
def test_a_claimed_applied_source_is_revoked_beside_a_newer_comment(
    harness: Callable[..., Harness],
) -> None:
    """The approval covers a draft revised from a session's own comment."""
    comments = (
        _marker_comment("IC_A", _OLD),
        _marker_comment("IC_B", "2026-11-11T00:00:00Z"),
    )
    h = _approved_from(harness, "comment:IC_A", comments, "IC_A")
    _revision(h)
    add_stations(add_turn(h.runner, REVISED, tier="large"))
    h.run()
    assert len(_revoked()) == 1
    assert _book(h).applied == "comment:IC_B"


@pytest.mark.parametrize(
    "updates",
    [_rows("use redis"), {"plan_approved_at": _APPROVED_AT}],
    ids=["no-approval", "no-fingerprint"],
)
def test_no_stale_line_without_a_complete_approval(updates: dict[str, object]) -> None:
    task = make_task(ticket_id=TICKET).model_copy(update=updates)
    comment = make_comment(
        "IC_A", body=f"x\n{MARKER}", created_at="2026-11-30T00:00:00Z"
    )
    state = tracker_state(make_snapshot_from([comment]), _MCP, task)
    assert state.source.friction == ()


def test_an_untrusted_applied_body_parks_as_unobserved(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates=_approve())
    applied = "body:" + "a" * 64
    _seed(h, LeadingBlock(applied=applied))
    before = h.draft_path().read_text(encoding="utf-8")
    _snap(h, body=_BODY_SECTION, association="NONE")
    result = h.run()
    _assert_parked_unobserved(h, result, applied, before, waits=False)
    assert result.blocker is not None
    assert _LOOKUP_HINT not in result.blocker.details
    assert "reason=author_untrusted" in result.blocker.details
    assert (
        "preflight-resolutions-unbound: body reason=author_untrusted"
        in result.friction_highlights
    )


def test_an_applied_body_with_a_failed_lookup_says_the_lookup_may_have_failed(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates=_approve())
    applied = "body:" + "a" * 64
    _seed(h, LeadingBlock(applied=applied))
    before = h.draft_path().read_text(encoding="utf-8")
    _snap(h, body=_BODY_SECTION)
    h.gh.reply(*issue_api_args(TICKET), returncode=1)
    result = h.run()
    _assert_parked_unobserved(h, result, applied, before)
    assert len([r for r in h.gh.records if "api" in r.argv]) == 2
    assert result.blocker is not None
    assert _LOOKUP_HINT in result.blocker.details
    (line,) = [
        f
        for f in result.friction_highlights
        if f.startswith("resolutions-source-unobserved: ")
    ]
    assert _LOOKUP_HINT in line


def test_an_unobserved_comment_source_gives_no_body_hint(tmp_path: Path) -> None:
    run = _unit_run(tmp_path, LeadingBlock(applied="comment:A"))
    snapshot = make_snapshot_from([], body=_BODY_SECTION, author_association=None)
    state = tracker_state(snapshot, SnapshotContext(github=True), run.task)
    out = resume_gate(run, _McpTarget(), _resume_draft(), state)
    assert isinstance(out, _Exit)
    assert out.result.blocker is not None
    assert _LOOKUP_HINT not in out.result.blocker.details


@freeze_time(_NOW)
@pytest.mark.parametrize("claimed", [False, True], ids=["own", "claimed"])
def test_a_settlement_from_the_hardening_comment_needs_it_unclaimed(
    harness: Callable[..., Harness], claimed: bool
) -> None:
    claims = _claims("IC_A") if claimed else []
    h = harness(task_updates={**_rows("use redis"), "posted_comments": claims})
    _seed(h, LeadingBlock(applied=_row_source()))
    _snap(h, (("p1", _PARK_BODY, _OLD), _marker_comment("IC_A", _NEW)))
    _settling_turn(h, [{"item_id": "A1", "token": "ADOPTED", "source": "IC_A"}])
    add_stations(h.runner)
    result = h.run()
    assert result.resolution_consumed is not claimed
    stdin = str(h.plan_calls[0]["stdin"])
    section = stdin.split("BEGIN CW-INJECTED: Binding pre-flight resolutions", 1)[1]
    section = section.split("END CW-INJECTED", 1)[0]
    assert ("R1: use redis" in section) is not claimed


# --- the snapshot could not be recorded --------------------------------------------


def _unrecorded(h: Harness, *, marked: bool = True) -> None:
    """The ticket still fetches, its snapshot does not (no envelope reply)."""
    body = _BODY_SECTION if marked else "plain"
    h.gh.reply(
        *("issue", "view", TICKET, "--json", "body"), stdout=json.dumps({"body": body})
    )
    h.gh.reply(*_VIEW, returncode=1)


@pytest.mark.parametrize("fast_path", [False, True], ids=["row-delta", "fast-path"])
def test_an_unrecorded_snapshot_parks_a_resumed_draft_before_the_gate(
    harness: Callable[..., Harness], fast_path: bool
) -> None:
    h = harness(task_updates={**_approve(), **_rows("use redis")})
    _seed(h, LeadingBlock(applied=_row_source() if fast_path else "none"))
    before = h.draft_path().read_text(encoding="utf-8")
    _unrecorded(h)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_missing_context"
    assert result.blocker.retry_eligible is True
    assert "could not record a ticket snapshot" in result.blocker.details
    assert h.runner.calls == []
    assert _revoked() == []
    assert _row().plan_approved_at is not None
    assert h.draft_path().read_text(encoding="utf-8") == before


def test_an_unrecorded_snapshot_without_the_marker_keeps_the_fast_path(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates={**_approve(), **_rows("use redis")})
    _seed(h, LeadingBlock(applied=_row_source()))
    _unrecorded(h, marked=False)
    add_stations(h.runner)
    assert h.run().status == "stage_complete"
    assert h.plan_calls == []


def test_a_failed_prefetch_of_a_resumed_draft_is_the_same_retryable_block(
    harness: Callable[..., Harness],
) -> None:
    """With no snapshot and no ticket text, nothing says whether a marker is there."""
    h = harness(task_updates={**_approve(), **_rows("use redis")})
    _seed(h, LeadingBlock(applied="none"))
    h.gh.reply("issue", "view", TICKET, returncode=1)
    h.gh.reply("issue", "view", TICKET, "--json", "body", returncode=1)
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_missing_context"
    assert result.blocker.retry_eligible is True
    assert "gh could not fetch ticket" in result.blocker.details
    assert h.runner.calls == []
    assert _revoked() == []


def test_a_strangers_resolutions_comment_dates_a_decision_answer(
    tmp_path: Path,
) -> None:
    """Whoever wrote the binding resolutions, they may answer a decision."""
    run = _unit_run(tmp_path, LeadingBlock(applied="none"))
    comment = make_comment("A", body=f"x\n{MARKER}", author_id="someone")
    note = make_comment("B", body="1: use redis")
    state = tracker_state(make_snapshot_from([comment, note]), _MCP, run.task)
    outcome = SettleOutcome()
    module = "cw.codex_plan._decisions"
    with (
        patch(f"{module}.current_ledger"),
        patch(f"{module}.answered_decision_ids", return_value={"PF-1"}) as answered,
    ):
        note_answered_decisions(run, outcome, state)
    (_park, _accepted, times, _newest) = answered.call_args.args
    assert list(times) == ["A"]
    assert run.answered_decisions == {"PF-1"}
