"""Tests for cw.codex_plan._ledger_review: the Plan Reviewer's ledger gate (#4254).

The gate runs inside the real station loop over a seeded dev-queue row, so
every verdict is read off the ``StationsOutcome`` a binding or advisory run
returns and off the ledger the review wrote.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from cw.auto_dev_result.schema._vocab import (
    PLAN_REVIEW_DEADLOCK_BLOCKER_REASON,
    PLAN_UNREVIEWABLE_BLOCKER_REASON,
)
from cw.codex_plan._exits import _advisory_stations
from cw.codex_plan._ledger_review import (
    advisory_failure_lines,
    binding_resolutions,
    ledger_verdict,
    not_recorded,
    open_finding_lines,
    record_revision_disputes,
    resolve_command,
    reviewer_context,
    reviewer_gate,
)
from cw.codex_plan._result import FindingDispute
from cw.codex_plan._revise import REVISION_HEADER, render_revision_prompt
from cw.codex_plan._revise import render_blocking_findings as render_blocking
from cw.codex_plan._rounds import _unconverged
from cw.codex_plan._run import _Run
from cw.codex_plan._stations import (
    PLAN_REVIEWER,
    PLAN_SOUNDNESS_REVIEWER,
    StationsOutcome,
    run_plan_stations,
)
from cw.codex_review import CODEX_ERROR
from cw.codex_runner import CodexRunResult
from cw.config import get_client
from cw.dev_queue import load_dev_queue
from cw.models.operator_resolution import OperatorResolution
from cw.plan_ledger import (
    FindingStatus,
    LedgerError,
    PlanLedger,
    current_ledger,
    open_obligations,
    plan_sections,
    write_ledger,
)
from cw.plan_ledger import _review as ledger_review
from cw.plan_review import (
    ADVISORY_UNUSABLE_PREFIX,
    OPEN_DECISIONS_HEADER,
    PLAN_DELTA_DOWNGRADE_FRICTION_PREFIX,
    PLAN_DISPUTE_IGNORED_PREFIX,
    PLAN_LEDGER_CONTEXT_UNAVAILABLE_PREFIX,
    PLAN_LEDGER_NOT_RECORDED_PREFIX,
    PLAN_RULE_DOWNGRADE_FRICTION_PREFIX,
    PLAN_STATION_WRITE_RESTORED_PREFIX,
    PLAN_STATUS_IGNORED_PREFIX,
    VerdictReason,
)
from cw.usage_flow import MUST_FIX_LINE_PREFIX, OPEN_DECISIONS_DETAILS_HEADER
from tests._codex_review_helpers import TEST_OWNER
from tests._shared.plan_round_harness import PLAN
from tests._shared.plan_round_harness import ledger as _ledger
from tests._shared.plan_round_harness import stations as _stations
from tests._shared.review_builders import reviewer_reply
from tests._tool_fakes import (
    ScriptedCodexRunner,
    station_findings_doc,
    stdin_contains,
)
from tests.test_codex_plan_run import MISSING_TEST_RULE, SID, Harness, add_turn, harness
from tests.test_plan_ledger_models import LINEAGE, _record
from tests.test_plan_ledger_models import _ledger as _build_ledger

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from cw.codex_plan._stations import StationBlock
    from cw.plan_ledger import LedgerFinding
    from tests._tool_fakes import CodexReply

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")
__all__ = ["harness"]

_MUST_FIX = "MUST_FIX"
_SHOULD_FIX = "SHOULD_FIX"
_PARKED_AT = datetime(2026, 11, 1, tzinfo=UTC)
_RESOLVE = "cw dev-queue resolve 42 -c test --file <decisions.md>"
_PARK_TURN = {
    "status": "ambiguities_pending_resolution",
    "ambiguities": [{"question": "Blue or red?"}],
    "next_actions": ["user_resolve_ambiguities"],
}


def _id(number: int = 1) -> str:
    return f"PF-{LINEAGE[:8]}-{number}"


def _rec(number: int = 1, **updates: object) -> LedgerFinding:
    return _record(_id(number), **updates)


def _gap(number: int = 1, **updates: object) -> LedgerFinding:
    """An open MUST_FIX gap that gates."""
    fields: dict[str, object] = {
        "original_severity": _MUST_FIX,
        "effective_severity": _MUST_FIX,
    }
    return _rec(number, **{**fields, **updates})


def _preset(
    *records: LedgerFinding,
    carried: Sequence[LedgerFinding] = (),
    baseline: str | None = PLAN,
    **updates: object,
) -> PlanLedger:
    """An open lineage on the codex harness row (ticket 42, client test)."""
    base = _build_ledger(_rec(), ticket_id="42", client="test")
    return base.model_copy(
        update={
            "findings": tuple(records),
            "carried_obligations": tuple(carried),
            "reviewed_sections": plan_sections(baseline) if baseline else (),
            **updates,
        }
    )


def _seeded(
    harness: Callable[..., Harness],
    ledger: PlanLedger,
    *,
    resolutions: Sequence[OperatorResolution] = (),
) -> Harness:
    """A harness whose row already holds *ledger*."""
    updates: dict[str, object] = {"plan_ledger_digest": write_ledger(ledger)}
    if resolutions:
        updates["operator_resolutions"] = list(resolutions)
    return harness(task_updates=updates)


def _run(h: Harness) -> _Run:
    (row,) = load_dev_queue().tasks
    return _Run(
        runner=h.runner,
        task=row,
        client=get_client("test"),
        worktree=h.worktree,
        sid=SID,
        sess_name="sess",
        model=None,
        reasoning_effort=None,
    )


def _resolution(round_: int, text: str) -> OperatorResolution:
    return OperatorResolution(
        text=text,
        recorded_at=datetime(2026, 11, 2, tzinfo=UTC),
        actor="o",
        round=round_,
    )


def _finding(
    severity: str = _MUST_FIX,
    summary: str | None = None,
    *,
    kind: str = "gap",
    **extra: object,
) -> dict[str, object]:
    return {
        "severity": severity,
        "file": ".cw/plan.md",
        "line_start": None,
        "line_end": None,
        "summary": summary or f"{severity} {kind}",
        "consequence": "the plan misleads",
        "suggested_fix": "revise it",
        "evidence": "the plan text",
        "confidence": "HIGH",
        "check": "1",
        "category": "Other",
        "rule_id": None,
        "rule_evidence": "",
        "kind": kind,
        "cause": None,
        **extra,
    }


def _status(
    finding_id: str, status: str, cause: str | None = None
) -> dict[str, object]:
    return {"id": finding_id, "status": status, "cause": cause}


def _doc(
    findings: Sequence[Mapping[str, object]] = (),
    statuses: Sequence[Mapping[str, object]] = (),
    *,
    status: str = "ok",
) -> CodexRunResult:
    document = {
        "reviewer_role": PLAN_REVIEWER,
        "status": status,
        "detail": "checked the plan",
        "findings": list(findings),
        "statuses": list(statuses),
    }
    return CodexRunResult(
        returncode=0, stdout="", stderr="", output_file_content=json.dumps(document)
    )


def _review(
    h: Harness,
    reply: CodexReply,
    *,
    binding: bool = True,
    plan_text: str = PLAN,
    run: _Run | None = None,
) -> tuple[StationsOutcome, ScriptedCodexRunner, _Run]:
    """Both stations over *plan_text* through the ledger gate, as the exits run them."""
    run = run or _run(h)
    runner = (
        ScriptedCodexRunner()
        .add(
            stdin_contains(f"You are the {PLAN_SOUNDNESS_REVIEWER}"),
            station_findings_doc(PLAN_SOUNDNESS_REVIEWER),
        )
        .add(stdin_contains(f"You are the {PLAN_REVIEWER}"), reply)
    )
    outcome = run_plan_stations(
        runner=runner,
        worktree=h.worktree,
        plan_text=plan_text,
        model=None,
        reasoning_effort=None,
        session_id=SID,
        binding=binding,
        owner=TEST_OWNER,
        reviewer_context=reviewer_context(run, plan_text),
        reviewer_gate=reviewer_gate(run, plan_text, binding=binding),
    )
    return outcome, runner, run


def _block(outcome: StationsOutcome) -> StationBlock:
    assert outcome.block is not None
    return outcome.block


def _gap_line(number: int = 1, summary: str = "s") -> str:
    return f"- {PLAN_REVIEWER} [{_MUST_FIX}] {_id(number)} {summary} — c (fix: f)"


def _decision_section(*lines: str) -> str:
    return (
        f"{OPEN_DECISIONS_HEADER}\n"
        + "\n".join(lines)
        + f"\nRecord each choice with: {_RESOLVE}"
    )


# --- the reviewer's context ----------------------------------------------------


def test_context_is_empty_on_a_clean_first_pass(
    harness: Callable[..., Harness],
) -> None:
    assert reviewer_context(_run(harness()), PLAN) == ""


def test_context_is_empty_for_a_ledger_with_no_records_or_baseline(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(baseline=None))
    assert reviewer_context(_run(h), PLAN) == ""


def test_context_lists_open_ids_with_evidence_and_disputes(
    harness: Callable[..., Harness],
) -> None:
    opened = _gap(
        1,
        section_heading="## Summary",
        summary="Missing test",
        consequence="it breaks",
        suggested_fix="add one",
        evidence="line one\nline two",
        dispute_evidence=("planner says no", "second\nline"),
    )
    decision = _rec(3, kind="decision")
    h = _seeded(
        harness,
        _preset(
            opened,
            _rec(2, status="resolved", summary="Fixed thing"),
            decision,
            _rec(4, record_only=True, summary="legacy"),
            carried=(
                _rec(5, summary="Carried open"),
                _rec(6, status="resolved", summary="Carried done"),
            ),
        ),
    )
    context = reviewer_context(_run(h), PLAN)
    assert context == (
        "## Findings Ledger\n\n### Open findings\n\n"
        f"- {_id(1)} [MUST_FIX gap] (## Summary):"
        " Missing test — it breaks (fix: add one)\n"
        "  evidence: line one\n  line two\n"
        "  planner dispute: planner says no\n"
        "  planner dispute: second\n  line\n"
        f"- {_id(3)} [SHOULD_FIX decision] (no section): s — c (fix: f)\n"
        "  evidence: e\n"
        f"- {_id(5)} [SHOULD_FIX gap] (no section): Carried open — c (fix: f)\n"
        "  evidence: e\n\n"
        f"### Resolved findings\n\n- {_id(2)} Fixed thing\n\n"
        "## Changed Sections\n\n(none)"
    )
    assert _id(4) not in context
    assert _id(6) not in context


def test_a_ledger_with_no_open_or_resolved_ids_lists_none(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset())
    assert reviewer_context(_run(h), PLAN) == (
        "## Findings Ledger\n\n### Open findings\n\n(none)\n\n"
        "### Resolved findings\n\n(none)\n\n## Changed Sections\n\n(none)"
    )


def test_context_lists_changed_and_deleted_headings(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_gap()))
    edited = PLAN.replace("## Non-Goals\n\n- none", "## Non-Goals\n\n- changed")
    edited = edited.replace("## Ambiguities\n\nNO_AMBIGUITIES\n", "")
    section = reviewer_context(_run(h), edited).split("## Changed Sections\n\n")[1]
    lines = section.splitlines()
    assert "- ## Non-Goals" in lines
    assert "- ## Ambiguities (deleted)" in lines
    assert "- ## Summary" not in lines


def test_a_new_preamble_is_a_changed_section(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_gap()))
    section = reviewer_context(_run(h), f"A preamble.\n\n{PLAN}").split(
        "## Changed Sections\n\n"
    )[1]
    assert section.splitlines() == ["- (preamble)"]


def test_context_has_no_changed_sections_without_a_baseline(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_gap(), baseline=None))
    context = reviewer_context(_run(h), PLAN)
    assert context.startswith("## Findings Ledger")
    assert "## Changed Sections" not in context


def test_context_carries_the_row_resolutions_oldest_first(
    harness: Callable[..., Harness],
) -> None:
    rows = [_resolution(2, "use sqlite"), _resolution(1, "use redis")]
    expected = "## Operator Resolutions\n\n- Round 1: use redis\n- Round 2: use sqlite"
    alone = _seeded(harness, _preset(baseline=None), resolutions=rows)
    assert reviewer_context(_run(alone), PLAN) == expected


def test_context_carries_the_ticket_resolutions_beside_the_row(
    harness: Callable[..., Harness],
) -> None:
    rows = [_resolution(1, "use redis")]
    run = _run(_seeded(harness, _preset(baseline=None), resolutions=rows))
    context = reviewer_context(replace(run, hardening="R1: use sqlite"), PLAN)
    assert context == (
        "## Operator Resolutions\n\nR1: use sqlite\n\nRow entries win point by point "
        "where they conflict with the above:\n\n- Round 1: use redis"
    )


def test_resolutions_follow_the_ledger_sections(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_gap()), resolutions=[_resolution(1, "use redis")])
    context = reviewer_context(_run(h), PLAN)
    assert context.index("## Changed Sections") < context.index(
        "## Operator Resolutions"
    )
    assert context.endswith("- Round 1: use redis")


def test_an_untrusted_ledger_gives_an_empty_context_and_no_lines(
    harness: Callable[..., Harness],
) -> None:
    run = _run(harness(task_updates={"plan_ledger_digest": "a" * 64}))
    assert reviewer_context(run, PLAN) == ""
    assert open_finding_lines(run) == []


@pytest.mark.parametrize("active", [False, True])
def test_reviewer_context_shows_the_gating_severity(
    monkeypatch: pytest.MonkeyPatch, harness: Callable[..., Harness], active: bool
) -> None:
    """A rule downgrade shows MUST_FIX off and SHOULD_FIX on; a delta one SHOULD_FIX."""
    monkeypatch.setattr(ledger_review, "RULE_BAR_ACTIVE", active)
    rule_downgrade = _rec(1, original_severity=_MUST_FIX)
    delta_downgrade = _rec(2, original_severity=_MUST_FIX, outside_delta=True)
    h = _seeded(harness, _preset(rule_downgrade, delta_downgrade))
    run = _run(h)
    shown = _SHOULD_FIX if active else _MUST_FIX
    context = reviewer_context(run, PLAN)
    assert f"- {_id(1)} [{shown} gap]" in context
    assert f"- {_id(2)} [SHOULD_FIX gap]" in context
    lines = open_finding_lines(run)
    assert [line.split(" ", 3)[1:3] for line in lines] == [
        [_id(1), f"[{shown}"],
        [_id(2), "[SHOULD_FIX"],
    ]


def test_open_finding_lines_skip_resolved_and_record_only_records(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(
        harness,
        _preset(
            _gap(1, summary="Open one"),
            _rec(2, status="resolved"),
            _rec(3, record_only=True),
            carried=(_rec(4, kind="decision", summary="Carried decision"),),
        ),
    )
    assert open_finding_lines(_run(h)) == [
        f"- {_id(1)} [MUST_FIX gap] Open one — c (fix: f)",
        f"- {_id(4)} [SHOULD_FIX decision] Carried decision — c (fix: f)",
    ]


def test_the_reviewer_prompt_carries_the_context(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_gap(summary="Missing test")))
    _outcome, runner, _ = _review(h, reviewer_reply())
    reviewer_stdin, soundness_stdin = (str(c["stdin"]) for c in runner.calls)
    assert f"- {_id(1)} [MUST_FIX gap] (no section): Missing test" in reviewer_stdin
    assert "## Findings Ledger" not in soundness_stdin


# --- binding_resolutions, not_recorded, resolve_command -----------------------------


def test_binding_resolutions_is_none_without_any(
    harness: Callable[..., Harness],
) -> None:
    assert binding_resolutions(_run(harness())) is None


def test_the_resolve_command_names_the_ticket_and_client(
    harness: Callable[..., Harness],
) -> None:
    assert resolve_command(_run(harness())) == _RESOLVE


def test_not_recorded_logs_the_class_and_adds_a_token(
    harness: Callable[..., Harness], caplog: pytest.LogCaptureFixture
) -> None:
    run = _run(harness())
    with caplog.at_level(logging.WARNING, logger="cw.codex_plan._ledger_review"):
        not_recorded(run, OSError("disk full secret"))
    assert run.ledger_friction == [f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}OSError"]
    (message,) = (r.getMessage() for r in caplog.records)
    assert message == "plan ledger not recorded ticket_id=42 client=test error=OSError"


# --- statuses: invalid sets block, valid ones apply -----------------------------


def test_invalid_statuses_give_plan_unreviewable(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_gap()))
    outcome, runner, _ = _review(h, _doc())
    block = _block(outcome)
    assert block.reason == PLAN_UNREVIEWABLE_BLOCKER_REASON
    assert block.details == (
        f"{PLAN_REVIEWER} returned invalid statuses: {_id(1)}: no status"
    )
    assert block.must_fix == ()
    assert block.asked_ids == ()
    assert block.retry_eligible is False
    assert block.role == PLAN_REVIEWER
    assert len(runner.calls) == 1
    stored = _ledger()
    assert not stored.reviewed
    assert stored.findings[0].status is FindingStatus.OPEN


@pytest.mark.parametrize(
    ("statuses", "message"),
    [
        (
            [_status(_id(1), "open"), _status(_id(1), "open")],
            f"{_id(1)}: status given 2 times",
        ),
        (
            [_status(_id(1), "open"), _status(_id(9), "open")],
            "1 status(es) name ids not on the ledger",
        ),
        (
            [_status(_id(1), "reopened"), _status(_id(2), "resolved")],
            f"{_id(1)}: an open id needs open or resolved",
        ),
        (
            [_status(_id(1), "open"), _status(_id(2), "open")],
            f"{_id(2)}: a resolved id takes resolved or reopened",
        ),
    ],
    ids=["duplicate", "unknown-id", "reopened-on-open", "open-on-resolved"],
)
def test_each_status_error_is_reported(
    harness: Callable[..., Harness],
    statuses: list[dict[str, object]],
    message: str,
) -> None:
    h = _seeded(harness, _preset(_gap(1), _rec(2, status="resolved")))
    outcome, _runner, _ = _review(h, _doc(statuses=statuses))
    block = _block(outcome)
    assert block.reason == PLAN_UNREVIEWABLE_BLOCKER_REASON
    assert message in block.details
    assert block.details.startswith(f"{PLAN_REVIEWER} returned invalid statuses: ")


def test_valid_statuses_apply_and_clear_the_gate(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_gap()))
    outcome, runner, _ = _review(h, reviewer_reply())
    assert outcome.block is None
    assert len(runner.calls) == 2
    assert _ledger().findings[0].status is FindingStatus.RESOLVED


def test_an_advisory_review_needs_no_valid_statuses(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_gap()))
    outcome, runner, _ = _review(h, _doc(), binding=False)
    assert outcome.block is None
    assert len(runner.calls) == 2
    assert _ledger().findings[0].status is FindingStatus.OPEN


def test_a_resolved_status_on_a_resolved_id_is_ignored_with_a_token(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_rec(1, status="resolved")))
    outcome, _runner, run = _review(h, _doc(statuses=[_status(_id(1), "resolved")]))
    assert outcome.block is None
    assert run.ledger_friction == [
        f"{PLAN_STATUS_IGNORED_PREFIX}{PLAN_REVIEWER} {_id(1)} reason=already_resolved"
    ]
    assert _ledger().findings[0].status is FindingStatus.RESOLVED


def test_a_resolved_and_reopened_pair_blocks_and_keeps_the_reopening(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_gap(status="resolved")))
    add_turn(h.runner, PLAN)
    _stations(
        h,
        reviewer=[
            _doc(
                statuses=[
                    _status(_id(1), "resolved"),
                    _status(_id(1), "reopened", "the Summary changed"),
                ]
            )
        ],
    )
    result = h.run()
    assert result.blocker is not None
    assert result.blocker.reason == PLAN_UNREVIEWABLE_BLOCKER_REASON
    assert result.blocker.details == (
        f"{PLAN_REVIEWER} returned invalid statuses: {_id(1)}: status given 2 times"
    )
    stored = _ledger()
    assert stored.findings[0].status is FindingStatus.REOPENED
    assert not stored.completed


# --- the gate's records and tokens ----------------------------------------------


def test_a_reviewer_with_nothing_to_record_leaves_the_ledger_alone(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    crash = CodexRunResult(returncode=2, stdout="", stderr="boom")
    outcome, _runner, _ = _review(h, crash)
    assert _block(outcome).reason == CODEX_ERROR
    (row,) = load_dev_queue().tasks
    assert row.plan_ledger_digest is None


def test_a_degraded_reviewer_records_but_the_structural_block_stands(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset())
    outcome, runner, _ = _review(
        h, _doc([_finding(_SHOULD_FIX)], status="degraded"), plan_text=PLAN
    )
    block = _block(outcome)
    assert block.reason == PLAN_UNREVIEWABLE_BLOCKER_REASON
    assert "returned status degraded" in block.details
    assert len(runner.calls) == 1
    stored = _ledger()
    assert len(stored.findings) == 1
    assert not stored.reviewed


def test_a_binding_write_failure_is_codex_error_and_not_retryable(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_gap()))
    with patch(
        "cw.codex_plan._ledger_review.record_station_review",
        side_effect=OSError("disk full"),
    ):
        outcome, runner, run = _review(h, reviewer_reply())
    block = _block(outcome)
    assert block.reason == CODEX_ERROR
    assert block.details == "plan ledger not recorded: OSError"
    assert block.retry_eligible is False
    assert block.must_fix == ()
    assert len(runner.calls) == 1
    assert run.ledger_friction == [f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}OSError"]


def test_a_ledger_error_on_a_binding_write_is_codex_error(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_gap()))
    with patch(
        "cw.codex_plan._ledger_review.record_station_review",
        side_effect=LedgerError("no row"),
    ):
        outcome, _runner, run = _review(h, reviewer_reply())
    assert _block(outcome).details == "plan ledger not recorded: LedgerError"
    assert run.ledger_friction == [f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}LedgerError"]


def test_an_advisory_write_failure_is_only_a_friction_token(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_gap()))
    with patch(
        "cw.codex_plan._ledger_review.record_station_review",
        side_effect=OSError("disk full"),
    ):
        outcome, runner, run = _review(h, reviewer_reply(), binding=False)
    assert outcome.block is None
    assert len(runner.calls) == 2
    assert run.ledger_friction == [f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}OSError"]


def test_an_untrusted_ledger_blocks_codex_error_on_a_binding_run(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates={"plan_ledger_digest": "a" * 64})
    outcome, runner, run = _review(h, reviewer_reply())
    block = _block(outcome)
    assert block.reason == CODEX_ERROR
    assert block.details == "plan ledger untrusted: missing"
    assert block.retry_eligible is False
    assert len(runner.calls) == 1
    # The context read failed first; the record step decided (#4397 R5).
    assert run.ledger_friction == [
        f"{PLAN_LEDGER_CONTEXT_UNAVAILABLE_PREFIX}LedgerUntrustedError"
    ]


def test_an_untrusted_ledger_is_only_friction_on_an_advisory_run(
    harness: Callable[..., Harness],
) -> None:
    """#4397 R1: every failed advisory-run ledger call keeps the park."""
    h = harness(task_updates={"plan_ledger_digest": "a" * 64})
    outcome, runner, run = _review(h, reviewer_reply(), binding=False)
    assert outcome.block is None
    assert len(runner.calls) == 2
    assert run.ledger_friction == [
        f"{PLAN_LEDGER_CONTEXT_UNAVAILABLE_PREFIX}LedgerUntrustedError",
        f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}LedgerUntrustedError",
    ]


@pytest.mark.parametrize("binding", [True, False])
def test_a_failed_context_read_is_a_token_and_still_reviews(
    harness: Callable[..., Harness], binding: bool
) -> None:
    """#4397 R3, R5: a transient read failure never stops the reviewer."""
    run = _run(_seeded(harness, _preset()))
    with patch(
        "cw.codex_plan._ledger_review.current_ledger", side_effect=OSError("gone")
    ):
        assert reviewer_context(run, PLAN) == ""
    token = f"{PLAN_LEDGER_CONTEXT_UNAVAILABLE_PREFIX}OSError"
    assert run.ledger_friction == [token]
    gate = reviewer_gate(run, PLAN, binding=binding)
    reviewed = StationsOutcome(None, plan_reviewed=True)
    assert gate(reviewed) is None
    assert run.ledger_friction == [token]


def test_the_park_lists_only_the_advisory_runs_own_failures(
    harness: Callable[..., Harness],
) -> None:
    """#4397: a binding round before the park keeps its token out of the list."""
    run = _run(harness())
    earlier = f"{PLAN_LEDGER_CONTEXT_UNAVAILABLE_PREFIX}OSError"
    run.ledger_friction.append(earlier)
    restored = StationsOutcome(None, restored_roles=(PLAN_REVIEWER,))
    with patch("cw.codex_plan._exits._run_stations", return_value=restored):
        _, failures = _advisory_stations(run, PLAN)
    token = f"{PLAN_STATION_WRITE_RESTORED_PREFIX}{PLAN_REVIEWER}"
    assert run.ledger_friction == [earlier, token]
    (line,) = failures
    assert line.startswith(f"- {token}")


def test_an_unusable_advisory_review_is_a_token_before_the_early_return(
    harness: Callable[..., Harness],
) -> None:
    run = _run(harness())
    unusable = StationsOutcome(None, unusable=VerdictReason.REVIEWER_NOT_OK)
    assert reviewer_gate(run, PLAN, binding=False)(unusable) is None
    assert run.ledger_friction == [f"{ADVISORY_UNUSABLE_PREFIX}reviewer_not_ok"]


def test_an_unusable_binding_review_adds_no_token(
    harness: Callable[..., Harness],
) -> None:
    run = _run(harness())
    unusable = StationsOutcome(None, unusable=VerdictReason.REVIEWER_NOT_OK)
    assert reviewer_gate(run, PLAN, binding=True)(unusable) is None
    assert run.ledger_friction == []


def test_the_park_lines_keep_only_the_failure_tokens() -> None:
    kept = [
        f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}OSError",
        f"{PLAN_LEDGER_CONTEXT_UNAVAILABLE_PREFIX}OSError",
        f"{ADVISORY_UNUSABLE_PREFIX}reviewer_not_ok",
        f"{PLAN_STATION_WRITE_RESTORED_PREFIX}{PLAN_REVIEWER}",
    ]
    dropped = f"{PLAN_DELTA_DOWNGRADE_FRICTION_PREFIX}{PLAN_REVIEWER} PF-1"
    tokens = [token for each in kept for token in (dropped, each)]
    lines = advisory_failure_lines(tokens)
    assert lines[:3] == [f"- {token}" for token in kept[:3]]
    (restored,) = lines[3:]
    assert restored.startswith(f"- {kept[3]}")
    assert "`cw event tail --type read_only_role.refused`" in restored


def test_the_delta_downgrade_token_differs_from_the_rule_downgrade_token(
    harness: Callable[..., Harness],
) -> None:
    """A new unanchored MUST_FIX with no cause is outside the delta (R4)."""
    h = _seeded(harness, _preset())
    outcome, runner, run = _review(h, _doc([_finding()]))
    assert outcome.block is None
    assert len(runner.calls) == 2
    delta = (
        f"{PLAN_DELTA_DOWNGRADE_FRICTION_PREFIX}{PLAN_REVIEWER} {_id(1)}"
        " reason=outside_changed_sections MUST_FIX->SHOULD_FIX"
    )
    assert run.ledger_friction == [delta]
    (rule_token,) = [
        t
        for t in outcome.friction()
        if t.startswith(PLAN_RULE_DOWNGRADE_FRICTION_PREFIX)
    ]
    assert not rule_token.startswith(PLAN_DELTA_DOWNGRADE_FRICTION_PREFIX)
    assert delta not in outcome.friction()
    (record,) = _ledger().findings
    assert record.outside_delta
    assert record.effective_severity == _SHOULD_FIX
    assert record.original_severity == _MUST_FIX


@pytest.mark.parametrize("active", [False, True])
def test_a_rule_downgrade_gates_the_codex_lane_only_while_the_bar_is_off(
    monkeypatch: pytest.MonkeyPatch, harness: Callable[..., Harness], active: bool
) -> None:
    monkeypatch.setattr(ledger_review, "RULE_BAR_ACTIVE", active)
    outcome, runner, _ = _review(harness(), _doc([_finding()]))
    if active:
        assert outcome.block is None
        assert len(runner.calls) == 2
    else:
        block = _block(outcome)
        assert block.reason == PLAN_UNREVIEWABLE_BLOCKER_REASON
        assert len(block.must_fix) == 1
        assert len(runner.calls) == 1
    (token,) = [
        t
        for t in outcome.friction()
        if t.startswith(PLAN_RULE_DOWNGRADE_FRICTION_PREFIX)
    ]
    assert token.startswith("plan rule downgrade: ")
    (record,) = _ledger().findings
    assert record in open_obligations(_ledger())


@pytest.mark.parametrize("active", [False, True])
def test_a_mapped_must_fix_gates_the_codex_lane(
    monkeypatch: pytest.MonkeyPatch, harness: Callable[..., Harness], active: bool
) -> None:
    monkeypatch.setattr(ledger_review, "RULE_BAR_ACTIVE", active)
    mapped = _finding(
        rule_id="C1.4", rule_evidence="no Touch-point Contract section is present"
    )
    outcome, _runner, _ = _review(harness(), _doc([mapped]))
    assert _block(outcome).reason == PLAN_UNREVIEWABLE_BLOCKER_REASON


def test_a_new_finding_with_a_cause_gates(harness: Callable[..., Harness]) -> None:
    h = _seeded(harness, _preset())
    outcome, _runner, run = _review(
        h,
        _doc(
            [_finding(cause="the Summary section was rewritten", **MISSING_TEST_RULE)]
        ),
    )
    assert _block(outcome).must_fix
    assert run.ledger_friction == []
    (record,) = _ledger().findings
    assert record.cause == "the Summary section was rewritten"
    assert not record.outside_delta


def test_a_citation_must_fix_on_unanchored_text_still_gates(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset())
    citation = _finding(
        check="5", category="Citation", rule_evidence="quote 'use redis' unmatched"
    )
    outcome, _runner, run = _review(h, _doc([citation]))
    (line,) = _block(outcome).must_fix
    assert line.startswith(f"- {PLAN_REVIEWER} [MUST_FIX] {_id(1)} MUST_FIX gap")
    assert run.ledger_friction == []
    (record,) = _ledger().findings
    assert record.mechanical
    assert not record.outside_delta


def test_a_nit_keeps_its_severity_outside_the_delta(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset())
    outcome, _runner, run = _review(h, _doc([_finding("NIT")]))
    assert outcome.block is None
    assert run.ledger_friction == []
    assert _ledger().findings[0].effective_severity == "NIT"


def test_a_reopening_without_cause_is_downgraded_with_a_token(
    harness: Callable[..., Harness],
) -> None:
    resolved = _gap(
        1, status="resolved", section_heading="## Summary", section_hash=_summary_hash()
    )
    h = _seeded(harness, _preset(resolved))
    outcome, _runner, run = _review(h, _doc(statuses=[_status(_id(1), "reopened")]))
    assert outcome.block is None
    assert run.ledger_friction == [
        f"{PLAN_DELTA_DOWNGRADE_FRICTION_PREFIX}{PLAN_REVIEWER} {_id(1)}"
        " reason=reopened_without_cause MUST_FIX->SHOULD_FIX"
    ]
    (record,) = _ledger().findings
    assert record.status is FindingStatus.REOPENED
    assert record.outside_delta


def test_a_reopening_with_a_cause_gates_without_a_token(
    harness: Callable[..., Harness],
) -> None:
    resolved = _gap(
        1, status="resolved", section_heading="## Summary", section_hash=_summary_hash()
    )
    h = _seeded(harness, _preset(resolved))
    reply = _doc(statuses=[_status(_id(1), "reopened", "the Summary was edited")])
    outcome, _runner, run = _review(h, reply)
    assert _block(outcome).asked_ids == (_id(1),)
    assert run.ledger_friction == []
    assert _ledger().findings[0].status is FindingStatus.REOPENED


def _summary_hash() -> str:
    (summary,) = [s for s in plan_sections(PLAN) if s.heading == "## Summary"]
    return summary.sha256


# --- the verdict blocks ----------------------------------------------------------


def test_a_clear_ledger_has_no_verdict(harness: Callable[..., Harness]) -> None:
    h = _seeded(harness, _preset(_rec(1, status="resolved")))
    run = _run(h)
    assert ledger_verdict(run, current_ledger(run.client, "42")) is None


def test_a_first_pass_gap_blocks_with_its_line_and_asked_id(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(baseline=None))
    outcome, runner, _ = _review(
        h, _doc([_finding(summary="Missing X", **MISSING_TEST_RULE)])
    )
    block = _block(outcome)
    line = (
        f"- {PLAN_REVIEWER} [MUST_FIX] {_id(1)} Missing X"
        " — the plan misleads (fix: revise it)"
    )
    assert block.reason == PLAN_UNREVIEWABLE_BLOCKER_REASON
    assert block.details == f"{PLAN_REVIEWER} MUST_FIX findings:\n{line}"
    assert block.must_fix == (line,)
    assert block.asked_ids == (_id(1),)
    assert block.role == PLAN_REVIEWER
    assert block.restates_findings is True
    assert block.retry_eligible is False
    assert block.decision_section == ""
    assert len(runner.calls) == 1


def test_a_decision_block_lists_decisions_and_has_empty_must_fix(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(baseline=None))
    outcome, _runner, _ = _review(
        h,
        _doc([_finding(summary="Pick a store", kind="decision", **MISSING_TEST_RULE)]),
    )
    block = _block(outcome)
    section = _decision_section(
        f"- {PLAN_REVIEWER} (decision) [MUST_FIX] {_id(1)} Pick a store"
        " — the plan misleads"
    )
    assert block.reason == PLAN_UNREVIEWABLE_BLOCKER_REASON
    assert block.details == section
    assert block.decision_section == section
    assert block.must_fix == ()
    assert block.asked_ids == ()
    assert block.role == PLAN_REVIEWER
    assert block.retry_eligible is False


def test_gap_and_deadlock_blocks_list_open_decisions(
    harness: Callable[..., Harness],
) -> None:
    decision = _rec(
        2,
        kind="decision",
        summary="Pick a store",
        consequence="the plan misleads",
    )
    decisions = _decision_section(
        f"- {PLAN_REVIEWER} (decision) [SHOULD_FIX] {_id(2)} Pick a store"
        " — the plan misleads"
    )
    h = _seeded(harness, _preset(_gap(1), decision))
    outcome, _runner, _ = _review(
        h, _doc(statuses=[_status(_id(1), "open"), _status(_id(2), "open")])
    )
    block = _block(outcome)
    assert block.reason == PLAN_UNREVIEWABLE_BLOCKER_REASON
    assert block.details == (
        f"{PLAN_REVIEWER} MUST_FIX findings:\n{_gap_line()}\n{decisions}"
    )
    assert block.must_fix == (_gap_line(),)
    assert block.decision_section == decisions
    assert "(decision)" not in "\n".join(block.must_fix)
    prompt = render_revision_prompt(body=PLAN, findings=list(block.must_fix))
    assert prompt.startswith(REVISION_HEADER)
    assert "(decision)" not in prompt
    assert OPEN_DECISIONS_HEADER not in prompt
    comment = render_blocking([block])
    assert f"### {PLAN_REVIEWER} — MUST_FIX\n\n{_gap_line()}\n\n{decisions}" in comment


def test_a_deadlock_block_lists_open_decisions_and_the_other_gaps(
    harness: Callable[..., Harness],
) -> None:
    decision = _rec(3, kind="decision", summary="Pick a store")
    ledger = _preset(
        _gap(1, stuck_rounds=2),
        _gap(2, summary="Other gap"),
        decision,
        deadlocked_ids=(_id(1),),
        deadlock_parked_at=_PARKED_AT,
    )
    h = _seeded(harness, ledger)
    statuses = [_status(_id(n), "open") for n in (1, 2, 3)]
    outcome, runner, _ = _review(h, _doc(statuses=statuses))
    block = _block(outcome)
    decisions = _decision_section(
        f"- {PLAN_REVIEWER} (decision) [SHOULD_FIX] {_id(3)} Pick a store — c"
    )
    assert block.reason == PLAN_REVIEW_DEADLOCK_BLOCKER_REASON
    assert block.role == PLAN_REVIEWER
    assert block.retry_eligible is False
    assert block.details == (
        f"{PLAN_REVIEWER} deadlock on {_id(1)}. Release it with: {_RESOLVE}\n"
        f"{_gap_line(1)}\n{_gap_line(2, 'Other gap')}\n{decisions}"
    )
    assert block.decision_section == decisions
    assert len(block.must_fix) == 1
    assert "(decision)" not in block.must_fix[0]
    assert len(runner.calls) == 1


def test_a_deadlock_entry_carries_both_sides_and_the_rule(
    harness: Callable[..., Harness],
) -> None:
    both = _gap(
        1,
        stuck_rounds=2,
        dispute_count=2,
        evidence="reviewer line\nsecond line",
        dispute_evidence=("planner one", "planner two\nmore"),
    )
    held = _gap(2, dispute_count=2, summary="Held", dispute_evidence=("only side",))
    stuck = _gap(3, stuck_rounds=3, summary="Stuck")
    h = _seeded(
        harness,
        _preset(
            both,
            held,
            stuck,
            deadlocked_ids=(_id(1), _id(2), _id(3)),
            deadlock_parked_at=_PARKED_AT,
        ),
    )
    statuses = [_status(_id(n), "open") for n in (1, 2, 3)]
    outcome, _runner, _ = _review(h, _doc(statuses=statuses))
    block = _block(outcome)
    assert block.must_fix == (
        f"{_gap_line(1)}\n"
        "  Reviewer evidence: reviewer line\n  second line\n"
        "  Planner dispute: planner one\n"
        "  Planner dispute: planner two\n  more\n"
        "  Rule: section unchanged across 2 post-revision reviews;"
        " dispute held 2 times",
        f"{_gap_line(2, 'Held')}\n"
        "  Reviewer evidence: e\n"
        "  Planner dispute: only side\n"
        "  Rule: dispute held 2 times",
        f"{_gap_line(3, 'Stuck')}\n"
        "  Reviewer evidence: e\n"
        "  Planner dispute: none\n"
        "  Rule: section unchanged across 3 post-revision reviews",
    )
    for entry in block.must_fix:
        first, *rest = entry.splitlines()
        assert first.startswith(MUST_FIX_LINE_PREFIX)
        assert all(line.startswith("  ") for line in rest)


def test_a_deadlock_block_names_the_resolve_command(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(
        harness,
        _preset(
            _gap(1, stuck_rounds=2),
            deadlocked_ids=(_id(1),),
            deadlock_parked_at=_PARKED_AT,
        ),
    )
    outcome, _runner, _ = _review(h, _doc(statuses=[_status(_id(1), "open")]))
    block = _block(outcome)
    assert _RESOLVE in block.details.splitlines()[0]
    assert resolve_command(_run(h)) == _RESOLVE


def _stuck_gap(stuck_rounds: int) -> LedgerFinding:
    return _gap(
        1,
        section_heading="## Summary",
        section_hash=_summary_hash(),
        review_section_hash=_summary_hash(),
        stuck_rounds=stuck_rounds,
    )


def test_a_first_post_revision_review_of_an_unchanged_section_counts_one(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(
        harness,
        _preset(
            _gap(1, section_heading="## Summary", section_hash=_summary_hash()),
            pending_revision_ids=(_id(1),),
        ),
    )
    first, _runner, _ = _review(h, _doc(statuses=[_status(_id(1), "open")]))
    assert _block(first).reason == PLAN_UNREVIEWABLE_BLOCKER_REASON
    stored = _ledger()
    assert stored.findings[0].stuck_rounds == 1
    assert stored.deadlocked_ids == ()
    assert stored.deadlock_parked_at is None


def test_a_second_post_revision_review_of_an_unchanged_section_deadlocks(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_stuck_gap(1), pending_revision_ids=(_id(1),)))
    outcome, runner, _ = _review(h, _doc(statuses=[_status(_id(1), "open")]))
    block = _block(outcome)
    assert block.reason == PLAN_REVIEW_DEADLOCK_BLOCKER_REASON
    assert block.must_fix[0].endswith(
        "  Rule: section unchanged across 2 post-revision reviews"
    )
    assert len(runner.calls) == 1
    stored = _ledger()
    assert stored.deadlocked_ids == (_id(1),)
    assert stored.deadlock_parked_at is not None


def test_a_held_dispute_deadlocks_and_a_resolution_releases_it(
    harness: Callable[..., Harness],
) -> None:
    held = _gap(1, dispute_count=2, dispute_evidence=("a", "b"))
    h = _seeded(harness, _preset(held))
    outcome, _runner, _ = _review(h, _doc(statuses=[_status(_id(1), "open")]))
    assert _block(outcome).reason == PLAN_REVIEW_DEADLOCK_BLOCKER_REASON
    assert _ledger().deadlocked_ids == (_id(1),)


def test_a_newer_row_resolution_releases_a_deadlock_before_the_review(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(
        harness,
        _preset(
            _gap(1, stuck_rounds=2, dispute_count=2, dispute_evidence=("x",)),
            deadlocked_ids=(_id(1),),
            deadlock_parked_at=_PARKED_AT,
        ),
        resolutions=[_resolution(1, "use redis")],
    )
    outcome, _runner, _ = _review(h, _doc(statuses=[_status(_id(1), "open")]))
    assert _block(outcome).reason == PLAN_UNREVIEWABLE_BLOCKER_REASON
    stored = _ledger()
    assert stored.deadlocked_ids == ()
    assert stored.findings[0].dispute_evidence == ("x",)


def test_block_details_match_the_usage_flow_prefixes(
    harness: Callable[..., Harness],
) -> None:
    assert OPEN_DECISIONS_HEADER == OPEN_DECISIONS_DETAILS_HEADER
    decision = _rec(3, kind="decision")
    # a gap block
    h = _seeded(harness, _preset(_gap(1), _gap(2), decision))
    statuses = [_status(_id(n), "open") for n in (1, 2, 3)]
    gap, _runner, _ = _review(h, _doc(statuses=statuses))
    gap_block = _block(gap)
    assert gap_block.reason == PLAN_UNREVIEWABLE_BLOCKER_REASON
    assert _gap_count(gap_block.details) == 2
    assert OPEN_DECISIONS_DETAILS_HEADER in gap_block.details.splitlines()
    # the unconverged details over the same block
    unconverged = _unconverged(gap_block)
    assert unconverged.details.startswith("plan review unresolved after 3 revisions:")
    assert _gap_count(unconverged.details) == 2
    assert OPEN_DECISIONS_DETAILS_HEADER in unconverged.details.splitlines()


def test_a_decision_only_and_a_deadlock_block_match_the_prefixes(
    harness: Callable[..., Harness],
) -> None:
    only = _seeded(harness, _preset(_rec(1, kind="decision")))
    outcome, _runner, _ = _review(only, _doc(statuses=[_status(_id(1), "open")]))
    details = _block(outcome).details
    assert _gap_count(details) == 0
    assert OPEN_DECISIONS_DETAILS_HEADER in details.splitlines()


def test_a_deadlock_detail_counts_one_gap_line_per_open_gap(
    harness: Callable[..., Harness],
) -> None:
    ledger = _preset(
        _gap(1, stuck_rounds=2),
        _gap(2),
        deadlocked_ids=(_id(1),),
        deadlock_parked_at=_PARKED_AT,
    )
    h = _seeded(harness, ledger)
    statuses = [_status(_id(n), "open") for n in (1, 2)]
    outcome, _runner, _ = _review(h, _doc(statuses=statuses))
    assert _gap_count(_block(outcome).details) == 2


def _gap_count(details: str) -> int:
    return sum(
        1 for line in details.splitlines() if line.startswith(MUST_FIX_LINE_PREFIX)
    )


# --- the park comment -------------------------------------------------------------


def test_a_park_comment_lists_the_open_ledger_findings(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(
        harness, _preset(_rec(1, summary="Open thing"), _rec(2, status="resolved"))
    )
    add_turn(h.runner, **_PARK_TURN)
    _stations(h, reviewer=[reviewer_reply()])
    result = h.run()
    assert result.status == "ambiguities_pending_resolution"
    (entry,) = h.entries()
    text = "".join(entry.parts)
    assert (
        "### Findings still open on the ledger\n\n"
        f"- {_id(1)} [SHOULD_FIX gap] Open thing — c (fix: f)"
    ) in text
    assert _id(2) not in text


# --- record_revision_disputes -------------------------------------------------------


def test_a_dispute_is_recorded_once_per_asked_id_with_a_token_for_the_rest(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_gap(1), _gap(2)))
    run = _run(h)
    ledger = record_revision_disputes(
        run,
        [_id(1), _id(2)],
        [
            FindingDispute(id=_id(1), evidence="   "),
            FindingDispute(id=_id(1), evidence="the plan says so"),
            FindingDispute(id=_id(1), evidence="again"),
            FindingDispute(id="PF-unlisted-1", evidence="x"),
        ],
    )
    assert run.ledger_friction == [
        f"{PLAN_DISPUTE_IGNORED_PREFIX}{PLAN_REVIEWER} reason={reason}"
        for reason in ("blank", "duplicate", "unlisted")
    ]
    assert ledger.pending_revision_ids == (_id(1), _id(2))
    stored = _ledger()
    assert stored.pending_revision_ids == (_id(1), _id(2))
    first, second = stored.findings
    assert first.dispute_evidence == ("the plan says so",)
    assert first.dispute_count == 1
    assert second.dispute_evidence == ()


def test_a_revision_without_disputes_still_records_the_asked_ids(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_gap(1)))
    run = _run(h)
    record_revision_disputes(run, [_id(1)], [])
    assert run.ledger_friction == []
    assert _ledger().pending_revision_ids == (_id(1),)


def test_a_codex_revision_never_counts_the_claude_lane_budget(
    harness: Callable[..., Harness],
) -> None:
    h = _seeded(harness, _preset(_gap(1)))
    run = _run(h)
    for _ in range(4):
        record_revision_disputes(run, [_id(1)], [])
    assert _ledger().revisions_used == 0
