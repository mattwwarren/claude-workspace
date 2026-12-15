"""The shared plan-review scenario table on both plan lanes (RFC 0024 P8).

The codex lane runs ``run_codex_plan_stage`` through the codex PLAN harness;
the Claude-native lane runs ``cw dev-queue plan-ledger`` through
``CliRunner``. Both must reach the same disposition, the same
``stage.errored`` ``error_kind`` (or none) and the same ledger end state.
On the Claude lane the parent emits ``stage.errored`` itself, so its
``error_kind`` is derived from the final verdict by the stage doc's rule,
which ``tests/test_plan_stage_doc_ledger_procedure.py`` pins to the doc. The
Claude model's own behaviour is not unit-testable; these drive the commands.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner

from cw.cli import main
from cw.codex_plan._revise import REVISION_HEADER
from cw.codex_plan._stations import PLAN_SOUNDNESS_REVIEWER
from cw.models import Stage
from cw.plan_ledger import FindingKind, PlanLedger, blocking_gaps, read_ledger
from tests._cli_review_helpers import _enter_operator_machine
from tests._shared.plan_round_harness import (
    PLAN,
    errored,
    ledger,
    revision,
    revision_calls,
    stations,
)
from tests._shared.plan_round_scenarios import (
    PARK,
    PROCEED,
    SCENARIO_IDS,
    SCENARIOS,
    SOUNDNESS_MUST_FIX,
    RoundScenario,
    reviewer_reply_for,
    soundness_must_fix,
)
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    install_acme_client,
    make_task,
    queue_row,
    seed_queue,
)
from tests._tool_fakes import revise_turn_result, stdin_contains
from tests.test_codex_plan_rounds import _disputing
from tests.test_codex_plan_run import Harness, add_turn, harness

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


pytestmark = pytest.mark.usefixtures("isolated_backend_layers")

__all__ = ["harness"]

_BLOCKED = {
    "plan_review_deadlock",
    "plan_review_unconverged",
    "plan_unsound",
    "plan_unreviewable",
}


def _end_state(stored: PlanLedger) -> dict[str, object]:
    park = stored.decision_park
    return {
        "deadlocked": bool(stored.deadlocked_ids),
        "open_gaps": len(blocking_gaps(stored)),
        "park_ordinal": None if park is None else park.ordinal,
        "park_items": 0 if park is None else len(park.finding_ids),
        "decisions": sum(r.kind is FindingKind.DECISION for r in stored.findings),
    }


def _assert_end(
    scenario: RoundScenario, action: str, revisions: int, stored: PlanLedger
) -> None:
    assert action == scenario.expected_action
    assert revisions == scenario.expected_revisions
    state = _end_state(stored)
    assert state["deadlocked"] is scenario.expected_deadlock
    assert state["park_ordinal"] == scenario.expected_park_ordinal
    if scenario.expected_park_ordinal is not None:
        assert state["park_items"] == state["decisions"] == 1


def ledger_for_row() -> PlanLedger:
    stored = read_ledger(queue_row())
    assert stored is not None
    return stored


# --- codex ---------------------------------------------------------------------


def _codex_revision(h: Harness, scenario: RoundScenario) -> None:
    for current, following in zip(scenario.rounds, scenario.rounds[1:], strict=False):
        if current.dispute is not None:
            reply = _disputing(following.plan_take, current.dispute)
            h.runner.add(stdin_contains(REVISION_HEADER), reply, times=1)
        else:
            revision(h, revise_turn_result(following.plan_take), times=1)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=SCENARIO_IDS)
def test_codex_lane(harness: Callable[..., Harness], scenario: RoundScenario) -> None:
    h = harness()
    add_turn(h.runner, PLAN)
    unsound = any(r.reply_kind == SOUNDNESS_MUST_FIX for r in scenario.rounds)
    stations(
        h,
        reviewer=[reviewer_reply_for(r.reply_kind) for r in scenario.rounds],
        soundness=soundness_must_fix() if unsound else None,
    )
    _codex_revision(h, scenario)
    result = h.run()
    if result.blocker is not None:
        action = result.blocker.reason
    elif result.status == "stage_complete":
        action = PROCEED
    else:
        action = result.status
    kinds = [payload["error_kind"] for payload in errored()]
    assert kinds == (
        [scenario.expected_error_kind] if scenario.expected_error_kind else []
    )
    _assert_end(scenario, action, len(revision_calls(h)), ledger())


# --- claude-native ---------------------------------------------------------------


def _invoke(runner: CliRunner, *args: str) -> dict[str, Any] | str:
    result = runner.invoke(
        main, ["dev-queue", "plan-ledger", *args, ACME_TICKET, "-c", ACME]
    )
    assert result.exit_code == 0, result.output
    if args[0] == "context":
        return result.stdout
    parsed: dict[str, Any] = json.loads(result.stdout)
    return parsed


def _write(tmp_path: Path, name: str, text: str) -> str:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def _claude_round(
    runner: CliRunner, tmp_path: Path, kind: str, plan: str
) -> dict[str, Any]:
    plan_path = _write(tmp_path, "plan-draft.md", plan)
    context = _invoke(runner, "context", "--plan", plan_path)
    assert isinstance(context, str)
    reply = reviewer_reply_for(kind)
    result = reply([], context) if callable(reply) else reply
    assert result.output_file_content is not None
    output = _write(tmp_path, "reviewer.json", result.output_file_content)
    verdict = _invoke(
        runner, "record", "--plan", plan_path, "--reviewer-output", output
    )
    assert isinstance(verdict, dict)
    if kind != SOUNDNESS_MUST_FIX or verdict["action"] != PROCEED:
        return verdict
    findings = {
        "verdict": "MUST_FIX",
        "findings": [
            {
                "summary": f"MUST_FIX finding from {PLAN_SOUNDNESS_REVIEWER}",
                "consequence": "the plan would mislead the implementer",
                "suggested_fix": "revise the plan section",
            }
        ],
    }
    soundness = _write(tmp_path, "plan-soundness.json", json.dumps(findings))
    sound = _invoke(
        runner,
        "record",
        "--plan",
        plan_path,
        "--station",
        "soundness",
        "--soundness-findings",
        soundness,
    )
    assert isinstance(sound, dict)
    return sound


def _error_kind(verdict: dict[str, Any]) -> str | None:
    """The stage doc's ``stage.errored`` rule for a final verdict."""
    action = str(verdict["action"])
    if action not in _BLOCKED:
        return None
    if action == "plan_unsound" and verdict["revisions_used"] > 0:
        return "plan_revision_failed"
    return action


@pytest.mark.parametrize("scenario", SCENARIOS, ids=SCENARIO_IDS)
def test_claude_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: RoundScenario
) -> None:
    install_acme_client(tmp_path, monkeypatch)
    _enter_operator_machine(monkeypatch, tmp_path)
    seed_queue([make_task(stage=Stage.PLAN, worktree_path=str(tmp_path))])
    runner = CliRunner()
    revisions = 0
    verdict: dict[str, Any] = {}
    for index, current in enumerate(scenario.rounds):
        verdict = _claude_round(runner, tmp_path, current.reply_kind, current.plan_take)
        if verdict["action"] != "revise" or index == len(scenario.rounds) - 1:
            break
        args = ["revise"]
        if current.dispute is not None:
            disputes = {
                "disputes": [
                    {"id": finding_id, "evidence": current.dispute}
                    for finding_id in verdict["asked_ids"]
                ]
            }
            args += ["--disputes", _write(tmp_path, "d.json", json.dumps(disputes))]
        receipt = _invoke(runner, *args)
        assert isinstance(receipt, dict)
        revisions = receipt["revisions_used"]
    assert _error_kind(verdict) == scenario.expected_error_kind
    _assert_end(scenario, str(verdict["action"]), revisions, ledger_for_row())
    if verdict["action"] == PARK:
        assert verdict["park_ordinal"] == scenario.expected_park_ordinal
        assert verdict["park_heading"] == "### Decision park 1"
