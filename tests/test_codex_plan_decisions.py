"""Tests for cw.codex_plan._decisions: decisions park for the developer (#4256).

At the first binding Plan Reviewer review that leaves an open decision, after
the deadlock check, the stage parks ``ambiguities_pending_resolution`` with
one comment carrying every open decision. A reviewer's ``resolved`` on a
decision counts only when an attributable settlement answered it; an
unanswered requeue re-emits the same park with no model turn.

Every stage test drives ``run_codex_plan_stage`` through the codex PLAN
harness; the time a park records is frozen.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from freezegun import freeze_time

from cw.auto_dev_result import AutoDevResult
from cw.auto_dev_result.parse import extract_block
from cw.codex_plan._decisions import (
    ALT_OTHER,
    RESOLVE_NEXT_ACTION,
    answered_decision_ids,
    decision_items,
    source_times,
)
from cw.codex_plan._post import (
    decision_park_heading,
    post_plan_comment,
    render_park_comment,
)
from cw.codex_plan._result import (
    PLAN_DECISION_UNATTRIBUTED_PREFIX,
    PLAN_MD_RELATIVE_PATH,
    on_disk_leading_block,
    read_resume_draft,
    write_plan_draft,
)
from cw.codex_plan._settle import ParkState, parse_item_id, validate_settlements
from cw.codex_plan._stations import PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER
from cw.codex_runner import CodexRunResult
from cw.context_queue_metadata import operator_resolutions_source
from cw.gh import agent_marked_body
from cw.models.operator_resolution import OperatorResolution
from cw.plan_ledger import (
    DecisionPark,
    FindingKind,
    FindingStatus,
    LedgerFinding,
    commit_ledger,
)
from tests._shared.plan_ledger_builders import make_ledger_finding
from tests._shared.plan_park_builders import PARK_BODY, settlement_claim
from tests._shared.plan_round_harness import (
    MUST_FIX,
    PARKED_AT,
    PLAN,
    REDISPATCHED_AT,
    conforming,
    document,
    gap_and_decision,
    ledger,
    must_fix,
    open_reply,
    redispatch,
    revision,
    revision_calls,
    row,
    snapshot,
    stations,
    take,
)
from tests._shared.review_builders import reviewer_reply
from tests._tool_fakes import (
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
    add_turn,
    harness,
    persisted_result,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")
__all__ = ["harness"]

_PARKED = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
_AFTER = _PARKED + timedelta(hours=1)
_BEFORE = _PARKED - timedelta(hours=1)
_PARK_SEEN_AT = "2026-12-15T10:30:00Z"
_PENDING = "ambiguities_pending_resolution"
_ITEM_LINE = re.compile(r"^\d+\. ", re.MULTILINE)
_SOUNDNESS = f"You are the {PLAN_SOUNDNESS_REVIEWER}"
_POST = "cw.codex_plan._run.post_plan_comment"
_TOKEN = (
    f"{PLAN_DECISION_UNATTRIBUTED_PREFIX}{PLAN_REVIEWER} {{}}"
    " reason=no_attributable_answer"
)


# --- helpers -------------------------------------------------------------------


def _decisions_doc(
    *severities: str, fixes: Sequence[str] = (), with_gap: bool = False
) -> CodexRunResult:
    """A reviewer reply raising one decision per severity (and a gap)."""
    doc = document(
        station_findings_doc(
            PLAN_REVIEWER,
            severity=severities[0],
            severities=severities[1:],
            plan_fields={"kind": "decision"},
        )
    )
    for finding, fix in zip(doc["findings"], fixes, strict=False):
        finding["suggested_fix"] = fix
    if with_gap:
        doc["findings"].extend(document(must_fix())["findings"])
    return CodexRunResult(0, "", "", output_file_content=json.dumps(doc))


def _decisions(stored: Any) -> list[LedgerFinding]:
    return [f for f in stored.findings if f.kind is FindingKind.DECISION]


def _gaps(stored: Any) -> list[LedgerFinding]:
    return [f for f in stored.findings if f.kind is FindingKind.GAP]


def _text(h: Harness, index: int = -1) -> str:
    return "".join(h.entries()[index].parts)


def _seen(text: str, cid: str = "p1", at: str = _PARK_SEEN_AT) -> tuple[str, str, str]:
    """A posted park comment as the next snapshot shows it."""
    return (cid, agent_marked_body(text), at)


def _resolution(at: datetime, round_: int = 1) -> OperatorResolution:
    return OperatorResolution(
        text=f"answer {round_}", recorded_at=at, actor="op", round=round_
    )


def _scan(
    h: Harness, plan: str, settlements: Sequence[dict[str, str]] = (), **sentinel: Any
) -> None:
    h.runner.add(
        stdin_contains(PLAN_TURN),
        plan_turn_result(
            plan,
            plan_sentinel(tier="small", ticket_id=TICKET, **sentinel),
            settlements=settlements,
        ),
        times=1,
    )


def _park_first(h: Harness, reply: CodexRunResult | None = None) -> str:
    """Dispatch 1: a binding review raising decisions parks; the posted text."""
    add_turn(h.runner, PLAN, times=1)
    stations(h, reviewer=[reply or _decisions_doc(MUST_FIX)])
    with freeze_time(PARKED_AT):
        result = h.run()
    assert result.status == _PENDING
    return _text(h)


def _answer_round(
    h: Harness,
    *,
    resolutions: Sequence[OperatorResolution],
    comments: Sequence[tuple[str, str, str]],
    settlements: Sequence[dict[str, str]] = (),
    plan: str | None = None,
) -> str:
    """Dispatch 2 setup: a row delta revision, then a scan making *settlements*."""
    text = plan or conforming(take(1))
    redispatch(h, operator_resolutions=list(resolutions), comments=comments)
    revision(h, revise_turn_result(text), times=1)
    _scan(h, text, settlements)
    return text


def _run_later(h: Harness) -> AutoDevResult:
    with freeze_time(REDISPATCHED_AT):
        return h.run()


def _claim(
    item_id: str = "A1", answer: str = "ALT-a", source: str = "row:1"
) -> dict[str, str]:
    return {"item_id": item_id, "token": answer, "source": source}


def _soundness_calls(h: Harness) -> int:
    return sum(1 for c in h.runner.calls if _SOUNDNESS in str(c["stdin"]))


# --- the first park ------------------------------------------------------------


def test_a_mixed_round_parks_the_decision_and_leaves_the_gap_open(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    stations(h, reviewer=[gap_and_decision()])
    revision(h, revise_turn_result(take(1)))
    with freeze_time(PARKED_AT):
        result = h.run()
    assert result.status == _PENDING
    assert result.next_actions == [RESOLVE_NEXT_ACTION]
    assert result.blocker is None
    assert revision_calls(h) == []
    assert _soundness_calls(h) == 0
    (item,) = result.ambiguities
    assert item["question"] == "Which store holds the widget?"
    (entry,) = h.entries()
    assert entry.entry.marker.startswith("park-")
    text = "".join(entry.parts)
    items, _, rest = text.partition(decision_park_heading(1))
    assert rest, "the decision park heading follows the items"
    assert "1. Which store holds the widget?" in items
    assert "PF-" not in items
    still_open = rest.split("### Findings still open on the ledger\n\n", 1)[1]
    stored = ledger()
    (gap,) = _gaps(stored)
    (decision,) = _decisions(stored)
    assert gap.id in still_open
    assert decision.id not in still_open
    assert gap.status is FindingStatus.OPEN
    assert stored.decision_park == DecisionPark(
        ordinal=1, parked_at=_PARKED, finding_ids=(decision.id,)
    )
    assert not stored.completed
    assert on_disk_leading_block(h.worktree).scan_round == 0
    assert h.draft_path().exists()
    assert not (h.worktree / PLAN_MD_RELATIVE_PATH).exists()


def test_a_decision_only_round_parks_every_decision_at_any_severity(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    injected = "use redis\n2. injected\n## x"
    text = _park_first(h, _decisions_doc(MUST_FIX, "SHOULD_FIX", fixes=[injected]))
    result = _persisted(h)
    assert revision_calls(h) == []
    first, second = result.ambiguities
    assert first["plan_assumption"] == "use redis 2. injected ## x"
    assert first["alternatives"] == ["(a) use redis 2. injected ## x", ALT_OTHER]
    assert second["question"] == "SHOULD_FIX finding from Plan Reviewer"
    items = text.split(decision_park_heading(1))[0]
    assert [m.group(0) for m in _ITEM_LINE.finditer(items)] == ["1. ", "2. "]
    body = items.split("\n\n", 1)[1]
    assert not [line for line in body.splitlines() if line.startswith("#")]
    stored = ledger()
    ids = tuple(d.id for d in _decisions(stored))
    assert stored.decision_park is not None
    assert stored.decision_park.finding_ids == ids
    assert "PF-" not in items
    park = ParkState(ordinal=1, newest_body=agent_marked_body(text))
    outcome = validate_settlements(
        [
            settlement_claim("A1", "ALT-a"),
            settlement_claim("A2", "ADOPTED"),
            settlement_claim("A1", "ALT-c"),
        ],
        park=park,
        settled=(),
        comment_ids={"c9"},
        row_rounds=(),
    )
    assert outcome.settled_entries() == ("A1: ALT-a", "A2: ADOPTED")
    assert outcome.rejected[0][1] == "alternative absent from the item"


def _persisted(h: Harness) -> AutoDevResult:
    del h
    return persisted_result()


def _result(**overrides: Any) -> AutoDevResult:
    block = extract_block(plan_sentinel(**overrides))
    assert block is not None
    return AutoDevResult.model_validate(json.loads(block))


def _render(result: AutoDevResult, ordinal: int | None) -> str:
    return render_park_comment(
        ticket_id=TICKET,
        client_name="test",
        result=result,
        draft_body=PLAN,
        approved_fingerprint=None,
        advisory_findings=(),
        decision_ordinal=ordinal,
    )


def test_the_park_text_names_its_ordinal_and_drops_the_approval_section() -> None:
    result = _result(
        tier="large",
        status=_PENDING,
        next_actions=[RESOLVE_NEXT_ACTION],
        ambiguities=[{"question": "Which store?"}],
    )
    first, second, plain = _render(result, 1), _render(result, 2), _render(result, None)
    assert first != second
    assert decision_park_heading(1) in first
    assert decision_park_heading(2) in second
    assert "### Approval requested" not in first
    assert "### Approval requested" in plain
    assert "### Decision park" not in plain
    legacy = render_park_comment(
        ticket_id=TICKET,
        client_name="test",
        result=result,
        draft_body=PLAN,
        approved_fingerprint=None,
        advisory_findings=(),
    )
    assert legacy == plain


# --- precedence ----------------------------------------------------------------


def test_the_park_beats_the_unconverged_check(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    late_decision = reviewer_reply(
        default_status="open", severity=MUST_FIX, plan_fields={"kind": "decision"}
    )
    stations(h, reviewer=[must_fix(), open_reply(), open_reply(), late_decision])
    for index in range(3):
        revision(h, revise_turn_result(take(index)), times=1)
    with freeze_time(PARKED_AT):
        result = h.run()
    assert result.status == _PENDING
    assert len(revision_calls(h)) == 3
    stored = ledger()
    assert [g.status for g in _gaps(stored)] == [FindingStatus.OPEN]
    assert stored.decision_park is not None


def test_invalid_statuses_still_block_before_open_decisions(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    stations(h, reviewer=[must_fix(), _decisions_doc(MUST_FIX)])
    revision(h, revise_turn_result(take(1)))
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "plan_unreviewable"
    assert result.blocker.details.startswith(f"{PLAN_REVIEWER} returned invalid")
    assert _decisions(ledger())
    assert h.entries() == []


# --- answers -------------------------------------------------------------------


def test_an_answered_decision_resolves_and_the_plan_completes(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    text = _park_first(h)
    _answer_round(
        h,
        resolutions=[_resolution(_AFTER)],
        comments=[_seen(text)],
        settlements=[_claim()],
    )
    stations(h, reviewer=[reviewer_reply()])
    result = _run_later(h)
    assert result.status == "stage_complete"
    assert "plan-stage item settled: A1 → ALT-a — round 1" in result.friction_highlights
    assert not [t for t in result.friction_highlights if "unattributed" in t]
    (decision,) = _decisions(ledger())
    assert decision.status is FindingStatus.RESOLVED
    assert (h.worktree / PLAN_MD_RELATIVE_PATH).exists()
    (resolutions_revision,) = revision_calls(h)
    assert "## Review findings to address" not in str(resolutions_revision["stdin"])


_SCAN_PARK = agent_marked_body(PARK_BODY)


@pytest.mark.parametrize(
    ("case", "at", "settlements", "scan_park_first", "ordinal"),
    [
        ("no-settlement", _AFTER, [], False, 2),
        ("older-source", _BEFORE, [_claim()], False, 2),
        ("equal-source", _PARKED, [_claim()], False, 2),
        ("ordinal-mismatch", _AFTER, [_claim("R2.A1")], True, 3),
        ("scan-park-newest", _AFTER, [_claim()], None, 2),
    ],
)
def test_an_unattributable_resolved_is_coerced_and_reparks(
    harness: Callable[..., Harness],
    case: str,
    at: datetime,
    settlements: list[dict[str, str]],
    scan_park_first: bool | None,
    ordinal: int,
) -> None:
    h = harness()
    text = _park_first(h)
    decision_id = ledger().findings[0].id
    if scan_park_first is None:
        comments = [("p1", _SCAN_PARK, _PARK_SEEN_AT)]
    elif scan_park_first:
        comments = [("p0", _SCAN_PARK, "2026-12-15T09:30:00Z"), _seen(text)]
    else:
        comments = [_seen(text)]
    _answer_round(
        h, resolutions=[_resolution(at)], comments=comments, settlements=settlements
    )
    stations(h, reviewer=[reviewer_reply()])
    result = _run_later(h)
    assert result.status == _PENDING, case
    assert _TOKEN.format(decision_id) in result.friction_highlights
    stored = ledger()
    (decision,) = _decisions(stored)
    assert decision.status is FindingStatus.OPEN
    assert stored.decision_park is not None
    assert stored.decision_park.ordinal == ordinal
    assert decision_park_heading(ordinal) in _text(h)
    markers = [entry.entry.marker for entry in h.entries()]
    assert len(markers) == 2
    assert len(set(markers)) == 2
    assert all(marker.startswith("park-") for marker in markers)


def test_a_settlement_lost_to_a_scan_park_is_not_carried_over(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    text = _park_first(h)
    (decision,) = _decisions(ledger())
    plan = conforming(take(1))
    redispatch(h, operator_resolutions=[_resolution(_AFTER)], comments=[_seen(text)])
    revision(h, revise_turn_result(plan), times=1)
    _scan(
        h,
        plan,
        [_claim()],
        status=_PENDING,
        next_actions=[RESOLVE_NEXT_ACTION],
        ambiguities=[{"question": "Which cache?"}],
    )
    stations(h, reviewer=[open_reply()])
    second = _run_later(h)
    assert second.status == _PENDING
    scan_text = _text(h)
    assert decision_park_heading(1) not in scan_text
    assert "A1: ALT-a" in h.draft_path().read_text(encoding="utf-8")
    redispatch(
        h,
        operator_resolutions=[_resolution(_AFTER)],
        comments=[_seen(text), _seen(scan_text, "p2", "2026-12-15T12:30:00Z")],
    )
    _scan(h, plan)
    stations(h, reviewer=[reviewer_reply()])
    with freeze_time("2026-12-15 13:00:00"):
        third = h.run()
    assert third.status == _PENDING
    assert _TOKEN.format(decision.id) in third.friction_highlights
    stored = ledger()
    assert stored.decision_park is not None
    assert stored.decision_park.ordinal == 3
    assert decision_park_heading(3) in _text(h)


def test_a_partial_answer_reparks_the_remainder(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    text = _park_first(h, _decisions_doc(MUST_FIX, "SHOULD_FIX", with_gap=True))
    first, second = _decisions(ledger())
    _answer_round(
        h,
        resolutions=[_resolution(_AFTER)],
        comments=[_seen(text)],
        settlements=[_claim()],
    )
    stations(h, reviewer=[reviewer_reply(overrides={1: "open", 2: "open"})])
    result = _run_later(h)
    assert result.status == _PENDING
    stored = ledger()
    one, two = _decisions(stored)
    assert one.status is FindingStatus.RESOLVED
    assert two.status is FindingStatus.OPEN
    assert [g.status for g in _gaps(stored)] == [FindingStatus.OPEN]
    assert stored.decision_park is not None
    assert stored.decision_park.ordinal == 2
    assert stored.decision_park.finding_ids == (second.id,)
    (item,) = result.ambiguities
    assert item["question"] == second.summary
    reparked = _text(h).split(decision_park_heading(2))[0]
    assert f"1. {second.summary}" in reparked
    assert first.summary not in reparked


def test_a_changed_answer_reaches_the_stage_as_a_reopening(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    text = _park_first(h, gap_and_decision())
    _answer_round(
        h,
        resolutions=[_resolution(_AFTER), _resolution(_AFTER, round_=2)],
        comments=[_seen(text)],
        settlements=[_claim(), _claim(answer="ALT-b", source="row:2")],
    )
    revision(h, revise_turn_result(conforming(take(2))), times=1)
    changed = reviewer_reply(
        default_status="open", reopen={0: "the answer was changed"}
    )
    stations(h, reviewer=[reviewer_reply(overrides={0: "open"}), changed])
    result = _run_later(h)
    assert result.status == _PENDING
    assert any(
        t.startswith("plan-stage settlements unmappable: 1 (A1: already settled")
        for t in result.friction_highlights
    )
    stored = ledger()
    (decision,) = _decisions(stored)
    assert decision.status is FindingStatus.REOPENED
    assert stored.decision_park is not None
    assert stored.decision_park.ordinal == 2
    assert stored.decision_park.finding_ids == (decision.id,)
    draft = h.draft_path().read_text(encoding="utf-8")
    assert draft.count("plan-stage-settled: A1: ALT-a") == 1


# --- the unanswered requeue ----------------------------------------------------


def _park_observed(h: Harness) -> str:
    """Dispatch 1 with a readable snapshot, so the next one has a fingerprint."""
    snapshot(h)
    return _park_first(h)


def test_an_unanswered_park_reemits_with_no_model_turn(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    text = _park_observed(h)
    first = _persisted(h)
    digest = _row_digest()
    rounds = on_disk_leading_block(h.worktree).scan_round
    for _ in range(3):
        h.runner.calls.clear()
        redispatch(h, comments=[_seen(text)])
        with patch(_POST, wraps=post_plan_comment) as post:
            again = _run_later(h)
        post.assert_not_called()
        assert h.runner.calls == []
        assert again.status == _PENDING
        assert again.ambiguities == first.ambiguities
        assert again.next_actions == [RESOLVE_NEXT_ACTION]
    assert len(h.entries()) == 1
    assert _row_digest() == digest
    assert on_disk_leading_block(h.worktree).scan_round == rounds


def _row_digest() -> str | None:
    digest: str | None = row().plan_ledger_digest
    return digest


@pytest.mark.parametrize("applied", [None, "none"])
def test_an_unobserved_requeue_reemits_and_reposts_idempotently(
    harness: Callable[..., Harness], applied: str | None
) -> None:
    h = harness()
    _park_observed(h)
    if applied is not None:
        _rewrite_book(h, applied=applied)
    marker = h.entries()[0].entry.marker
    h.runner.calls.clear()
    redispatch(h, observed=False)
    with patch(_POST, wraps=post_plan_comment) as post:
        again = _run_later(h)
    post.assert_called_once()
    assert h.runner.calls == []
    assert again.status == _PENDING
    assert [entry.entry.marker for entry in h.entries()] == [marker]


def _rewrite_book(h: Harness, **changes: object) -> None:
    """Rewrite the draft's leading block with *changes*, keeping its body."""
    draft = read_resume_draft(h.worktree)
    assert draft is not None
    book = replace(on_disk_leading_block(h.worktree), **changes)
    write_plan_draft(h.worktree, draft.body, book=book)


def test_an_already_applied_older_resolution_still_reemits(
    harness: Callable[..., Harness],
) -> None:
    resolutions = [_resolution(_BEFORE)]
    h = harness(task_updates={"operator_resolutions": resolutions})
    text = _park_observed(h)
    _rewrite_book(h, applied=operator_resolutions_source(resolutions))
    h.runner.calls.clear()
    redispatch(h, comments=[_seen(text)])
    again = _run_later(h)
    assert h.runner.calls == []
    assert again.status == _PENDING


@pytest.mark.parametrize(
    "case", ["unapplied-older-resolution", "newer-resolution", "tracker-delta"]
)
def test_a_requeue_with_news_runs_the_normal_flow(
    harness: Callable[..., Harness], case: str
) -> None:
    h = harness()
    text = _park_observed(h)
    h.runner.calls.clear()
    if case == "tracker-delta":
        redispatch(h, comments=[_seen(text)], body="the ticket body changed")
        _scan(h, PLAN)
    else:
        at = _BEFORE if case == "unapplied-older-resolution" else _AFTER
        _answer_round(h, resolutions=[_resolution(at)], comments=[_seen(text)])
    stations(h, reviewer=[open_reply()])
    _run_later(h)
    assert h.runner.calls != []


def test_a_park_whose_decision_was_resolved_runs_the_normal_flow(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    text = _park_observed(h)
    stored = ledger()
    (decision,) = _decisions(stored)
    resolved = stored.transition(
        decision.id,
        lineage_id=stored.lineage_id,
        from_status="open",
        to_status="resolved",
        expected_revision=stored.revision,
    )
    commit_ledger(resolved, expected_digest=_row_digest())
    h.runner.calls.clear()
    redispatch(h, comments=[_seen(text)])
    _scan(h, PLAN)
    stations(h, reviewer=[open_reply()])
    _run_later(h)
    assert h.runner.calls != []


def test_a_failed_park_record_blocks_codex_error(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    stations(h, reviewer=[_decisions_doc(MUST_FIX)])
    with patch(
        "cw.codex_plan._decisions.record_decision_park",
        side_effect=OSError("disk full"),
    ):
        result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == "codex_error"
    assert result.blocker.retry_eligible is False
    assert result.blocker.details == "plan ledger not recorded: OSError"
    assert h.entries() == []


# --- pure attribution ----------------------------------------------------------


_DECISION_PARK = DecisionPark(ordinal=1, parked_at=_PARKED, finding_ids=("PF-x-1",))
_SECOND_PARK = DecisionPark(ordinal=2, parked_at=_PARKED, finding_ids=("PF-x-1",))
_BODY_1 = f"{PARK_BODY}\n\n{decision_park_heading(1)}\n"
_BODY_2 = f"{PARK_BODY}\n\n{decision_park_heading(2)}\n"
_FRESH = {"row:1": _AFTER}


@pytest.mark.parametrize(
    ("claim", "times", "body", "park", "answered"),
    [
        ("A1", _FRESH, _BODY_1, _DECISION_PARK, {"PF-x-1"}),
        ("R2.A1", _FRESH, _BODY_1, _DECISION_PARK, set()),
        ("P1", _FRESH, _BODY_1, _DECISION_PARK, set()),
        ("A2", _FRESH, _BODY_1, _DECISION_PARK, set()),
        ("A1", {"row:1": _PARKED}, _BODY_1, _DECISION_PARK, set()),
        ("A1", {}, _BODY_1, _DECISION_PARK, set()),
        ("A1", _FRESH, PARK_BODY, _DECISION_PARK, set()),
        ("A1", _FRESH, None, _DECISION_PARK, set()),
        ("R2.A1", _FRESH, _BODY_2, _SECOND_PARK, {"PF-x-1"}),
        ("A1", _FRESH, _BODY_2, _SECOND_PARK, set()),
        ("R2.A1", _FRESH, _BODY_1, _SECOND_PARK, set()),
    ],
    ids=[
        "answered",
        "ordinal-mismatch",
        "premise-letter",
        "number-out-of-range",
        "source-at-park-time",
        "unknown-source",
        "not-the-decision-park",
        "no-park-body",
        "qualified-at-two",
        "bare-at-two",
        "heading-of-another-ordinal",
    ],
)
def test_answered_decision_ids(
    claim: str,
    times: dict[str, datetime],
    body: str | None,
    park: DecisionPark,
    answered: set[str],
) -> None:
    claims = [settlement_claim(claim, "ADOPTED", "row:1")]
    assert answered_decision_ids(park, claims, times, body) == answered


def test_parse_item_id() -> None:
    assert parse_item_id("A1") == (1, "A", 1)
    assert parse_item_id("R3.P12") == (3, "P", 12)
    assert parse_item_id("Q1") is None


def test_source_times_reads_rows_and_comment_times() -> None:
    naive = OperatorResolution(
        text="x",
        recorded_at=_PARKED.replace(tzinfo=None),
        actor="op",
        round=2,
    )
    comments: list[dict[str, object]] = [
        {"id": "c1", "createdAt": "2026-12-15T11:00:00Z"},
        {"id": "c2", "createdAt": "not a time"},
        {"id": "c3"},
    ]
    assert source_times([naive], comments) == {
        "row:2": _PARKED,
        "c1": _AFTER,
    }


def test_decision_items_never_carry_finding_ids() -> None:
    record = make_ledger_finding(
        "PF-abcdef12-7",
        kind="decision",
        summary="  ",
        suggested_fix="fix\nit",
        consequence="why",
        evidence="ev",
    )
    (item,) = decision_items([record])
    assert item == {
        "question": "(no summary)",
        "plan_assumption": "fix it",
        "alternatives": ["(a) fix it", ALT_OTHER],
        "why_it_matters": "why",
        "ticket_evidence": "ev",
    }
    assert "PF-" not in json.dumps(item)
