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
from cw.codex_plan._post import render_park_comment
from cw.codex_plan._result import (
    PLAN_MD_RELATIVE_PATH,
    on_disk_leading_block,
    read_resume_draft,
    write_plan_draft,
)
from cw.codex_plan._settle import ParkState, validate_settlements
from cw.codex_plan._stations import PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER
from cw.codex_plan._turn_io import record_ticket_snapshot
from cw.codex_runner import CodexRunResult
from cw.context_queue_metadata import operator_resolutions_source
from cw.gh import agent_marked_body
from cw.models import Stage
from cw.models.operator_resolution import OperatorResolution
from cw.models.posted_comment import ClaimedComment
from cw.plan_ledger import (
    DecisionPark,
    FindingKind,
    FindingStatus,
    LedgerFinding,
    commit_ledger,
)
from cw.plan_review import (
    ALT_OTHER,
    DECISION_PARK_UNPOSTED_PREFIX,
    PLAN_DECISION_UNATTRIBUTED_PREFIX,
    RESOLVE_NEXT_ACTION,
    decision_park_heading,
)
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
    add_turn,
    harness,
    park_text,
    persisted_result,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from tests._tool_fakes import CodexReply, WritingReply

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")
__all__ = ["harness"]

_PARKED = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
_AFTER = _PARKED + timedelta(hours=1)
_BEFORE = _PARKED - timedelta(hours=1)
_PARK_SEEN_AT = "2026-12-15T10:30:00Z"
_PENDING = "ambiguities_pending_resolution"
_ITEM_LINE = re.compile(r"^\d+\. ", re.MULTILINE)
_SOUNDNESS = f"You are the {PLAN_SOUNDNESS_REVIEWER}"
_UNPOSTED = f"{DECISION_PARK_UNPOSTED_PREFIX}1"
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


def _text(h: Harness) -> str:
    """The decision park's comment, as ``cw plan-comment --decision-park`` prints it."""
    assert h.entries() == []
    return park_text(h, "--decision-park")


def _seen(text: str, cid: str = "p1", at: str = _PARK_SEEN_AT) -> tuple[str, str, str]:
    """A posted park comment as the next snapshot shows it."""
    return (cid, agent_marked_body(text), at)


def _resolution(at: datetime, round_: int = 1) -> OperatorResolution:
    return OperatorResolution(
        text=f"answer {round_}", recorded_at=at, actor="op", round=round_
    )


def _scan(
    h: Harness,
    plan: str,
    settlements: Sequence[dict[str, str]] = (),
    *,
    records: bool = False,
    **sentinel: Any,
) -> None:
    """Script one scan turn; with *records* it stores a ticket snapshot mid-turn."""
    reply = plan_turn_result(
        plan,
        plan_sentinel(tier="small", ticket_id=TICKET, **sentinel),
        settlements=settlements,
    )

    def _recording(_argv: list[str], _stdin: str | None) -> WritingReply:
        record_ticket_snapshot(TICKET, "test", h.worktree)
        return reply

    h.runner.add(stdin_contains(PLAN_TURN), _recording if records else reply, times=1)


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
    assert _UNPOSTED in result.friction_highlights
    text = _text(h)
    items, _, rest = text.partition(decision_park_heading(1))
    assert rest, "the decision park heading follows the items"
    assert "1. Which store holds the widget?" in items
    assert "PF-" not in items
    stored = ledger()
    (gap,) = _gaps(stored)
    (decision,) = _decisions(stored)
    assert gap.id not in text
    assert "`A1`" in rest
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
    assert body.startswith("Draft fingerprint: `")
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
        sources={"c9": "answers"},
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
        ambiguities=result.ambiguities,
        premises=result.premises,
        tier=result.scope.tier,
        fingerprint="f" * 64,
        draft_body=PLAN,
        approved_fingerprint=None,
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
        # The decision park never reached the ticket, so the scan park is number 2.
        ("scan-park-newest", _AFTER, [_claim()], None, 3),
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
    assert f"{DECISION_PARK_UNPOSTED_PREFIX}{ordinal}" in result.friction_highlights


@pytest.mark.parametrize(
    ("text", "settled"), [("A1: use redis", True), ("1: use redis", False)]
)
def test_an_unposted_park_is_answered_only_by_its_exact_item_id(
    harness: Callable[..., Harness], text: str, settled: bool
) -> None:
    """#4601: the snapshot never shows the park; the row names the item or not."""
    h = harness()
    _park_first(h)
    answer = _resolution(_AFTER).model_copy(update={"text": text})
    _answer_round(h, resolutions=[answer], comments=[], settlements=[_claim()])
    stations(h, reviewer=[reviewer_reply()])
    result = _run_later(h)
    (decision,) = _decisions(ledger())
    if settled:
        assert result.status == "stage_complete"
        assert decision.status is FindingStatus.RESOLVED
        return
    assert result.status == _PENDING
    assert decision.status is FindingStatus.OPEN
    assert any("does not name the item id" in t for t in result.friction_highlights)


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
    scan_text = park_text(h)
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
        again = _run_later(h)
        assert _UNPOSTED not in again.friction_highlights
        assert h.runner.calls == []
        assert again.status == _PENDING
        assert again.ambiguities == first.ambiguities
        assert again.next_actions == [RESOLVE_NEXT_ACTION]
    assert h.entries() == []
    assert _row_digest() == digest
    assert on_disk_leading_block(h.worktree).scan_round == rounds


def _off_github_requeue(
    h: Harness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    comments: Sequence[tuple[str, str, str]],
) -> None:
    """Re-dispatch off GitHub over a stored snapshot holding *comments*."""
    redispatch(h, comments=comments)
    record_ticket_snapshot(TICKET, "test", h.worktree)
    _other_tracker(h, tmp_path, monkeypatch, servers={"codex": "linear"})
    h.runner.calls.clear()


@pytest.mark.parametrize("posted", [True, False])
def test_an_unanswered_park_runs_the_scan_off_github(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    posted: bool,
) -> None:
    """The stored snapshot may miss the answer, so only a turn can tell (#4601).

    The park it repeats keeps its number, so the printed ids still answer it.
    """
    h = harness()
    text = _park_observed(h)
    first_park = ledger().decision_park
    comments = [_seen(text)] if posted else []
    _off_github_requeue(h, tmp_path, monkeypatch, comments=comments)
    _scan(h, PLAN)
    stations(h, reviewer=[open_reply()])
    again = _run_later(h)
    assert len(h.plan_calls) == 1
    assert again.status == _PENDING
    assert ledger().decision_park == first_park
    assert (_UNPOSTED in again.friction_highlights) is not posted
    assert decision_park_heading(1) in _text(h)

    answer = _resolution(_AFTER + timedelta(hours=2))
    _answer_round(
        h,
        resolutions=[answer.model_copy(update={"text": "A1: use redis"})],
        comments=comments,
        settlements=[_claim()],
    )
    record_ticket_snapshot(TICKET, "test", h.worktree)
    stations(h, reviewer=[reviewer_reply()])
    with freeze_time("2026-12-15 15:00:00"):
        answered = h.run()
    assert answered.status == "stage_complete"
    assert not [t for t in answered.friction_highlights if "unattributed" in t]
    (decision,) = _decisions(ledger())
    assert decision.status is FindingStatus.RESOLVED


_MARKER_ANSWER = (
    "c1",
    "Answers\n<!-- auto-dev-preflight-resolutions -->\nnot sure yet",
    "2026-12-15T11:00:00Z",
)


@pytest.mark.parametrize(
    ("news", "ordinal"),
    [
        ("row-resolution", 2),
        ("comment-resolution", 2),
        ("new-gap", 2),
        # A scan park posted since took number 2.
        ("newer-park", 3),
    ],
)
def test_an_off_github_repark_with_news_takes_the_next_number(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    news: str,
    ordinal: int,
) -> None:
    h = harness()
    text = _park_observed(h)
    comments = [_seen(text)]
    reply = open_reply()
    if news == "comment-resolution":
        comments.append(_MARKER_ANSWER)
    elif news == "newer-park":
        comments.append(("p2", _SCAN_PARK, "2026-12-15T10:45:00Z"))
    elif news == "new-gap":
        reply = reviewer_reply(default_status="open", severity=MUST_FIX)
    _off_github_requeue(h, tmp_path, monkeypatch, comments=comments)
    if news == "row-resolution":
        redispatch(h, operator_resolutions=[_resolution(_AFTER)])
        record_ticket_snapshot(TICKET, "test", h.worktree)
    if news.endswith("resolution"):
        revision(h, revise_turn_result(conforming(take(1))), times=1)
        _scan(h, conforming(take(1)))
    else:
        _scan(h, PLAN)
    stations(h, reviewer=[reply])
    again = _run_later(h)
    assert again.status == _PENDING
    stored = ledger()
    assert stored.decision_park is not None
    assert stored.decision_park.ordinal == ordinal
    assert f"{DECISION_PARK_UNPOSTED_PREFIX}{ordinal}" in again.friction_highlights


def test_an_off_github_repark_over_a_reopened_decision_takes_the_next_number(
    harness: Callable[..., Harness], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing answered park 2, but the review changed which decisions are open."""
    h = harness()
    snapshot(h)
    first_text = _park_first(h, _decisions_doc(MUST_FIX, "SHOULD_FIX"))
    _answer_round(
        h,
        resolutions=[_resolution(_AFTER)],
        comments=[_seen(first_text)],
        settlements=[_claim()],
    )
    stations(h, reviewer=[reviewer_reply(overrides={1: "open"})])
    _run_later(h)
    second_park = ledger().decision_park
    assert second_park is not None
    assert second_park.ordinal == 2
    comments = [_seen(first_text), _seen(_text(h), "p2", "2026-12-15T12:30:00Z")]
    _off_github_requeue(h, tmp_path, monkeypatch, comments=comments)
    _scan(h, conforming(take(1)))
    reopens = reviewer_reply(
        default_status="open", reopen={0: "the answer was changed"}
    )
    stations(h, reviewer=[reopens])
    with freeze_time("2026-12-15 13:00:00"):
        third = h.run()
    assert third.status == _PENDING
    stored = ledger()
    assert stored.decision_park is not None
    assert stored.decision_park.ordinal == 3
    assert stored.decision_park.finding_ids == tuple(d.id for d in _decisions(stored))


def _first_park_off_github(
    h: Harness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    records: bool = True,
) -> str:
    """Dispatch 1 on a lane that never read GitHub itself; the posted text."""
    snapshot(h)
    _other_tracker(h, tmp_path, monkeypatch, servers={"codex": "linear"})
    _scan(h, PLAN, records=records)
    stations(h, reviewer=[_decisions_doc(MUST_FIX)])
    with freeze_time(PARKED_AT):
        result = h.run()
    assert result.status == _PENDING
    return _text(h)


def _requeue_off_github(
    h: Harness,
    at: str,
    *,
    comments: Sequence[tuple[str, str, str]] = (),
    body: str | None = None,
    reply: CodexReply | None = None,
    plan: str = PLAN,
) -> AutoDevResult:
    """A dispatch with no answer, whose scan turn records the snapshot."""
    redispatch(h, comments=comments, body=body)
    _scan(h, plan, records=True)
    stations(h, reviewer=[reply or open_reply()])
    with freeze_time(at):
        return h.run()


def _settle_by_item_id(
    h: Harness, comments: Sequence[tuple[str, str, str]]
) -> AutoDevResult:
    """The row answers ``A1`` to the printed park; the dispatch that reads it."""
    answer = _resolution(_AFTER + timedelta(hours=2))
    _answer_round(
        h,
        resolutions=[answer.model_copy(update={"text": "A1: use redis"})],
        comments=comments,
        settlements=[_claim()],
    )
    record_ticket_snapshot(TICKET, "test", h.worktree)
    stations(h, reviewer=[reviewer_reply()])
    with freeze_time("2026-12-15 15:00:00"):
        return h.run()


@pytest.mark.parametrize("posted", [True, False])
@pytest.mark.parametrize("first_turn_records", [True, False])
def test_a_park_first_made_off_github_keeps_its_number(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_turn_records: bool,
    posted: bool,
) -> None:
    """No snapshot exists before the first turn, and it may record none (#4601)."""
    h = harness()
    text = _first_park_off_github(h, tmp_path, monkeypatch, records=first_turn_records)
    first_park = ledger().decision_park
    comments = [_seen(text)] if posted else []
    for at in (REDISPATCHED_AT, "2026-12-15 12:30:00"):
        again = _requeue_off_github(h, at, comments=comments)
        assert again.status == _PENDING
        assert ledger().decision_park == first_park
        assert (_UNPOSTED in again.friction_highlights) is not posted

    answered = _settle_by_item_id(h, comments)
    assert answered.status == "stage_complete"
    assert not [t for t in answered.friction_highlights if "unattributed" in t]
    (decision,) = _decisions(ledger())
    assert decision.status is FindingStatus.RESOLVED


def test_an_off_github_body_edit_takes_the_next_number_once(
    harness: Callable[..., Harness], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness()
    _first_park_off_github(h, tmp_path, monkeypatch)
    edited = "the ticket body changed"
    second = _requeue_off_github(h, REDISPATCHED_AT, body=edited)
    assert f"{DECISION_PARK_UNPOSTED_PREFIX}2" in second.friction_highlights
    second_park = ledger().decision_park
    assert second_park is not None
    assert second_park.ordinal == 2

    _requeue_off_github(h, "2026-12-15 12:30:00", body=edited)
    assert ledger().decision_park == second_park


@pytest.mark.parametrize("severity", ["NIT", "SHOULD_FIX"])
def test_an_off_github_repark_over_a_new_advisory_finding_keeps_its_number(
    harness: Callable[..., Harness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    severity: str,
) -> None:
    h = harness()
    _first_park_off_github(h, tmp_path, monkeypatch)
    first_park = ledger().decision_park
    remark = reviewer_reply(default_status="open", severity=severity)
    again = _requeue_off_github(h, REDISPATCHED_AT, reply=remark)
    assert again.status == _PENDING
    assert len(_gaps(ledger())) == 1
    assert ledger().decision_park == first_park


def test_an_off_github_repark_over_an_answered_then_reopened_decision_is_new(
    harness: Callable[..., Harness], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Park 1 was answered and resolved; only the reviews opened it again."""
    h = harness()
    snapshot(h)
    text = _park_first(h)
    answer = (
        "c1",
        "Answers\n<!-- auto-dev-preflight-resolutions -->\nA1: use redis",
        "2026-12-15T11:00:00Z",
    )
    comments = [_seen(text), answer]
    h.runner = ScriptedCodexRunner()
    redispatch(h, comments=comments)
    revision(h, revise_turn_result(conforming(take(1))), times=1)
    _scan(h, conforming(take(1)), [_claim(source="c1")])
    stations(
        h,
        reviewer=[reviewer_reply()],
        soundness=must_fix(PLAN_SOUNDNESS_REVIEWER),
    )
    blocked = _run_later(h)
    assert blocked.blocker is not None
    (decision,) = _decisions(ledger())
    assert decision.status is FindingStatus.RESOLVED

    _off_github_requeue(h, tmp_path, monkeypatch, comments=comments)
    _scan(h, conforming(take(1)))
    reopens = reviewer_reply(
        default_status="open", reopen={0: "the answer was changed"}
    )
    stations(h, reviewer=[reopens])
    with freeze_time("2026-12-15 13:00:00"):
        third = h.run()
    assert third.status == _PENDING
    assert f"{DECISION_PARK_UNPOSTED_PREFIX}2" in third.friction_highlights
    park = ledger().decision_park
    assert park is not None
    assert park.ordinal == 2
    assert park.parked_at == datetime(2026, 12, 15, 13, 0, tzinfo=UTC)

    _requeue_off_github(
        h, "2026-12-15 14:00:00", comments=comments, plan=conforming(take(1))
    )
    assert ledger().decision_park == park


def _row_digest() -> str | None:
    digest: str | None = row().plan_ledger_digest
    return digest


@pytest.mark.parametrize("applied", [None, "none"])
def test_an_unobserved_requeue_reemits_and_says_the_park_is_unposted(
    harness: Callable[..., Harness], applied: str | None
) -> None:
    h = harness()
    _park_observed(h)
    if applied is not None:
        _rewrite_book(h, applied=applied)
    h.runner.calls.clear()
    redispatch(h, observed=False)
    again = _run_later(h)
    assert _UNPOSTED in again.friction_highlights
    assert h.runner.calls == []
    assert again.status == _PENDING
    assert h.entries() == []


def _rewrite_book(h: Harness, *, applied: str | None) -> None:
    """Rewrite the draft's leading block with *applied*, keeping its body."""
    draft = read_resume_draft(h.worktree)
    assert draft is not None
    book = replace(on_disk_leading_block(h.worktree), applied=applied)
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


# --- reported comments (#4598) ---

_APPLIED_ID = "IC_kwDORXDxKc8AAAAB5JTa6A"
_URL_CLAIM = "https://github.com/OWNER/REPO/issues/42#issuecomment-900"


def _park_with_applied_comment(
    harness: Callable[..., Harness], *claims: str
) -> Harness:
    """An unanswered decision park whose draft was revised from a comment."""
    resolutions = (
        _APPLIED_ID,
        "Answers\n<!-- auto-dev-preflight-resolutions -->\nR1: use redis",
        "2026-11-01T00:00:00Z",
    )
    h = harness()
    snapshot(h, [resolutions])
    text = _park_first(h)
    _rewrite_book(h, applied=f"comment:{_APPLIED_ID}")
    h.runner.calls.clear()
    redispatch(
        h,
        comments=[resolutions, _seen(text)],
        plan_approved_at=_BEFORE,
        plan_approved_fingerprint="f" * 64,
        posted_comments=[
            ClaimedComment(comment_id=c, session_id="s-0", stage=Stage.PLAN)
            for c in claims
        ],
    )
    return h


def test_hold_reemits_park_with_applied_comment_source(
    harness: Callable[..., Harness],
) -> None:
    """The held source reads as none, which is not an unapplied change."""
    h = _park_with_applied_comment(harness, _URL_CLAIM)
    again = _run_later(h)
    assert h.runner.calls == []
    assert again.status == _PENDING
    assert row().plan_approved_at == _BEFORE


def test_hold_does_not_reemit_over_a_claimed_applied_source(
    harness: Callable[..., Harness],
) -> None:
    h = _park_with_applied_comment(harness, _APPLIED_ID, _URL_CLAIM)
    _scan(h, PLAN)
    stations(h, reviewer=[open_reply()])
    _run_later(h)
    assert h.runner.calls != []
    assert row().plan_approved_at is None
    assert on_disk_leading_block(h.worktree).applied == "none"
