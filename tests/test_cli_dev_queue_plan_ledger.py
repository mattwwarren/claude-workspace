"""CLI end-to-end: ``cw dev-queue plan-ledger`` (RFC 0024 P8).

The claude-native plan stage runs ``context``, ``record``, ``revise`` and
``close`` against the row's findings ledger. These drive the commands through
``CliRunner`` on a seeded ``acme``/``ACM-1`` row; the service behaviour behind
them is covered in ``tests/test_plan_review_service.py``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from cw.cli import main
from cw.cli.dev_queue import plan_ledger as plan_ledger_cli
from cw.codex_plan._revise import render_blocking_findings
from cw.codex_plan._stations import StationBlock
from cw.events import read_events
from cw.gh.issues import BLOCKING_FINDINGS_HEADER
from cw.models import OrchestratorEventType, Stage
from cw.plan_ledger import read_ledger
from cw.plan_review import (
    PLAN_DISPUTE_IGNORED_PREFIX,
    PLAN_RULE_DOWNGRADE_FRICTION_PREFIX,
    CloseReceipt,
    LedgerVerdict,
    ReviseReceipt,
    render_rule_list,
)
from cw.plan_review import _service as service
from cw.plan_review._instructions import PLAN_REVIEWER_CLAUDE_OUTPUT_INSTRUCTIONS
from cw.plan_review._service import VERDICTS_NONE, VERDICTS_UNAVAILABLE
from cw.usage_flow import MUST_FIX_LINE_PREFIX
from tests._cli_review_helpers import _enter_operator_machine
from tests._loop_identity_helpers import (
    COMMIT_A,
    COMMIT_B,
    patch_checkout_identity,
    write_loop_record,
)
from tests._shared.plan_ledger_builders import PLAN_A
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    bound_session_for,
    install_acme_client,
    make_task,
    queue_row,
    seed_queue,
)

if TYPE_CHECKING:
    from pathlib import Path

    from click.testing import Result

_ROLE = "Plan Reviewer"
_PLANS = [PLAN_A.replace("Add the widget.", f"Add take {n}.") for n in range(5)]


@pytest.fixture(autouse=True)
def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_acme_client(tmp_path, monkeypatch)
    _enter_operator_machine(monkeypatch, tmp_path)


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def _seed(tmp_path: Path, *, with_session: bool = True, **updates: object) -> None:
    task = make_task(stage=Stage.PLAN, worktree_path=str(tmp_path), **updates)
    bound = with_session and task.session_id is not None
    seed_queue([task], [bound_session_for(task)] if bound else [])


def _file(tmp_path: Path, name: str, text: str) -> str:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def _finding(summary: str = "gap one", **fields: object) -> dict[str, object]:
    data: dict[str, object] = {
        "severity": "MUST_FIX",
        "file": ".cw/plan.md",
        "line_start": None,
        "line_end": None,
        "summary": summary,
        "consequence": "the plan would mislead the implementer",
        "suggested_fix": "revise the plan section",
        "evidence": "the plan text",
        "confidence": "HIGH",
    }
    data.update(fields)
    return data


def _binding_gap() -> dict[str, object]:
    return _finding(
        "Missing widget tests",
        check="2",
        rule_id="C2.1",
        rule_evidence="Files Modified lists src/cw/widget.py but no test file.",
        suggested_fix="List tests/test_widget.py in Files Modified.",
    )


def _message(
    *findings: dict[str, object], statuses: dict[str, str] | None = None
) -> str:
    return json.dumps(
        {
            "reviewer_role": _ROLE,
            "status": "ok",
            "detail": "checked",
            "findings": list(findings),
            "statuses": [
                {"id": key, "status": value, "cause": None}
                for key, value in (statuses or {}).items()
            ],
        }
    )


def _run(runner: CliRunner, sub: str, *args: str) -> Result:
    return runner.invoke(
        main, ["dev-queue", "plan-ledger", sub, ACME_TICKET, "-c", ACME, *args]
    )


def _record(
    runner: CliRunner, tmp_path: Path, message: str, plan: str = PLAN_A, *args: str
) -> LedgerVerdict:
    result = _run(
        runner,
        "record",
        "--plan",
        _file(tmp_path, "plan-draft.md", plan),
        "--reviewer-output",
        _file(tmp_path, "reviewer.json", message),
        *args,
    )
    assert result.exit_code == 0, result.output
    return LedgerVerdict.model_validate_json(result.stdout)


def _revise(runner: CliRunner, *args: str) -> ReviseReceipt:
    result = _run(runner, "revise", *args)
    assert result.exit_code == 0, result.output
    return ReviseReceipt.model_validate_json(result.stdout)


def _open() -> dict[str, str]:
    stored = read_ledger(queue_row())
    assert stored is not None
    return {r.id: "open" for r in stored.findings if r.status.value != "resolved"}


# --- option surface -------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--station", "soundness"], "requires --soundness-findings"),
        (["--soundness-findings", "x.json"], "requires --station soundness"),
        (
            ["--station", "soundness", "--soundness-findings", "x", "--advisory"],
            "--advisory",
        ),
        (
            [
                "--station",
                "soundness",
                "--soundness-findings",
                "x",
                "--quote-verdicts",
                "q",
            ],
            "--quote-verdicts",
        ),
        (
            [
                "--station",
                "soundness",
                "--soundness-findings",
                "x",
                "--park-comment",
                "p",
            ],
            "--park-comment",
        ),
        (
            [
                "--station",
                "soundness",
                "--soundness-findings",
                "x",
                "--quote-verdicts",
                "",
            ],
            "--quote-verdicts",
        ),
        (
            [
                "--station",
                "soundness",
                "--soundness-findings",
                "x",
                "--park-comment",
                "",
            ],
            "--park-comment",
        ),
    ],
)
def test_record_rejects_mixed_station_options(
    runner: CliRunner, tmp_path: Path, args: list[str], message: str
) -> None:
    _seed(tmp_path)
    result = _run(runner, "record", "--plan", _file(tmp_path, "p.md", PLAN_A), *args)
    assert result.exit_code == 2
    assert message in result.stderr


@pytest.mark.parametrize(
    ("sub", "option"),
    [
        ("context", "--disputes"),
        ("revise", "--plan"),
        ("close", "--plan"),
        ("close", "--disputes"),
        ("revise", "--advisory"),
    ],
)
def test_each_subcommand_takes_only_its_options(
    runner: CliRunner, tmp_path: Path, sub: str, option: str
) -> None:
    _seed(tmp_path)
    result = _run(runner, sub, option, "x")
    assert result.exit_code == 2
    assert "No such option" in result.stderr


@pytest.mark.parametrize(
    ("sub", "option", "extra"),
    [
        ("record", "--quote-verdicts", []),
        ("record", "--soundness-findings", ["--station", "soundness"]),
        ("revise", "--disputes", []),
        ("context", "--quote-verdicts", []),
    ],
)
def test_an_invalid_json_file_exits_one_naming_the_option(
    runner: CliRunner, tmp_path: Path, sub: str, option: str, extra: list[str]
) -> None:
    _seed(tmp_path)
    _record(runner, tmp_path, _message(_binding_gap()))
    bad = _file(tmp_path, "bad.json", '{"unexpected": true}')
    plan = [] if sub == "revise" else ["--plan", _file(tmp_path, "p.md", PLAN_A)]
    result = _run(runner, sub, *plan, *extra, option, bad)
    assert result.exit_code == 1
    assert f"Invalid {option} file" in result.stderr
    assert result.stdout == ""


def test_an_unreadable_input_file_exits_one(runner: CliRunner, tmp_path: Path) -> None:
    _seed(tmp_path)
    result = _run(runner, "context", "--plan", str(tmp_path / "absent.md"))
    assert result.exit_code == 1
    assert "Cannot read --plan file" in result.stderr


# --- the error class line (#4397 R6, R8) --------------------------------------------


def _class_lines(result: Result) -> list[str]:
    prefix = "plan ledger error class: "
    assert prefix not in result.stdout
    return [
        line.removeprefix(prefix)
        for line in result.stderr.splitlines()
        if line.startswith(prefix)
    ]


@pytest.mark.parametrize("sub", ["context", "record"])
def test_a_failed_command_names_its_error_class(
    runner: CliRunner, tmp_path: Path, sub: str
) -> None:
    _seed(tmp_path)
    result = _run(runner, sub, "--plan", str(tmp_path / "absent.md"))
    assert result.exit_code == 1
    assert _class_lines(result) == ["CwError"]
    assert "Error: Cannot read --plan file" in result.stderr
    assert result.stdout == ""


def test_an_unwritable_comment_file_is_an_error_class_not_a_traceback(
    runner: CliRunner, tmp_path: Path
) -> None:
    _seed(tmp_path)
    result = _run(
        runner,
        "record",
        "--plan",
        _file(tmp_path, "p.md", PLAN_A),
        "--reviewer-output",
        _file(tmp_path, "r.json", _message(_binding_gap())),
        "--comment-out",
        str(tmp_path / "absent" / "out.md"),
    )
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert _class_lines(result) == ["FileNotFoundError"]
    assert "Traceback" not in result.stderr
    assert result.stdout == ""


def test_an_untrusted_ledger_fails_a_binding_record_with_its_class(
    runner: CliRunner, tmp_path: Path
) -> None:
    _seed(tmp_path, plan_ledger_digest="a" * 64)
    result = _run(
        runner,
        "record",
        "--plan",
        _file(tmp_path, "p.md", PLAN_A),
        "--reviewer-output",
        _file(tmp_path, "r.json", _message()),
    )
    assert result.exit_code == 1
    assert _class_lines(result) == ["LedgerUntrustedError"]


def test_context_on_an_untrusted_ledger_still_prints_the_instructions(
    runner: CliRunner, tmp_path: Path
) -> None:
    """The reviewer needs its output rules whatever the ledger says."""
    _seed(tmp_path, plan_ledger_digest="a" * 64)
    result = _run(runner, "context", "--plan", _file(tmp_path, "p.md", PLAN_A))
    assert result.exit_code == 0, result.output
    assert result.stdout == service.unledgered_context_text(None) + "\n"
    assert _class_lines(result) == ["LedgerUntrustedError"]


def test_context_on_a_read_fault_still_prints_the_instructions(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fault(*_args: object) -> None:
        msg = "disk gone"
        raise OSError(msg)

    _seed(tmp_path)
    monkeypatch.setattr(service, "current_ledger", _fault)
    result = _run(runner, "context", "--plan", _file(tmp_path, "p.md", PLAN_A))
    assert result.exit_code == 0, result.output
    assert _class_lines(result) == ["OSError"]


# --- context ----------------------------------------------------------------------


def test_context_prints_the_ledger_verdicts_and_instructions(
    runner: CliRunner, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _record(runner, tmp_path, _message(_binding_gap()))
    (finding_id,) = _open()
    plan = _file(tmp_path, "p.md", _PLANS[1])
    unmatched = {
        "quotes_checked": 2,
        "unmatched": [{"quote": "q", "fragment": "frag", "line": 3, "trigger": "t"}],
    }
    verdicts = _file(tmp_path, "q.json", json.dumps(unmatched))
    listed = _run(runner, "context", "--plan", plan, "--quote-verdicts", verdicts)
    assert listed.exit_code == 0, listed.output
    assert finding_id in listed.stdout
    assert '"fragment": "frag"' in listed.stdout
    assert render_rule_list("claude") in listed.stdout
    assert listed.stdout.endswith(PLAN_REVIEWER_CLAUDE_OUTPUT_INSTRUCTIONS + "\n")
    with pytest.raises(json.JSONDecodeError):
        json.loads(listed.stdout)
    empty = _file(tmp_path, "e.json", '{"quotes_checked": 2, "unmatched": []}')
    none = _run(runner, "context", "--plan", plan, "--quote-verdicts", empty)
    assert VERDICTS_NONE in none.stdout
    assert VERDICTS_UNAVAILABLE in _run(runner, "context", "--plan", plan).stdout


def test_the_claude_rule_list_applies_check_5() -> None:
    claude = render_rule_list("claude")
    assert "Check 5 applies to it" in claude
    assert "so Check 5 is N/A." in render_rule_list("codex")
    assert "so Check 5 is N/A." not in claude


# --- record -----------------------------------------------------------------------


def test_record_prints_the_verdict_and_writes_the_comment(
    runner: CliRunner, tmp_path: Path
) -> None:
    _seed(tmp_path)
    out = tmp_path / "plan-blocking-findings.md"
    verdict = _record(
        runner, tmp_path, _message(_binding_gap()), PLAN_A, "--comment-out", str(out)
    )
    assert verdict.action.value == "revise"
    assert not any(
        t.startswith(PLAN_RULE_DOWNGRADE_FRICTION_PREFIX) for t in verdict.friction
    )
    text = out.read_text(encoding="utf-8")
    assert text == verdict.comment
    assert BLOCKING_FINDINGS_HEADER not in text.splitlines()
    stored = read_ledger(queue_row())
    assert stored is not None
    lines = tuple(line for line in text.splitlines() if line.startswith("- "))
    block = StationBlock(
        reason="plan_review_findings",
        details="",
        role=_ROLE,
        must_fix=lines,
        retry_eligible=False,
    )
    assert f"{BLOCKING_FINDINGS_HEADER}\n\n{text}" == render_blocking_findings([block])


def test_an_unmapped_gap_records_a_downgrade_without_a_blocking_comment(
    runner: CliRunner, tmp_path: Path
) -> None:
    _seed(tmp_path)
    out = tmp_path / "plan-blocking-findings.md"
    verdict = _record(
        runner, tmp_path, _message(_finding()), PLAN_A, "--comment-out", str(out)
    )
    assert verdict.action.value == "proceed"
    assert any(
        t.startswith(PLAN_RULE_DOWNGRADE_FRICTION_PREFIX) for t in verdict.friction
    )
    assert not out.exists()


def test_a_clean_record_writes_no_comment_file(
    runner: CliRunner, tmp_path: Path
) -> None:
    _seed(tmp_path)
    out = tmp_path / "plan-blocking-findings.md"
    verdict = _record(runner, tmp_path, _message(), PLAN_A, "--comment-out", str(out))
    assert verdict.action.value == "proceed"
    assert not out.exists()


def test_unconverged_details_are_counted_by_usage_flow(
    runner: CliRunner, tmp_path: Path
) -> None:
    _seed(tmp_path)
    verdict = _record(runner, tmp_path, _message(_binding_gap()))
    for plan in _PLANS[1:4]:
        _revise(runner)
        verdict = _record(runner, tmp_path, _message(statuses=_open()), plan)
    assert verdict.action.value == "plan_review_unconverged"
    counted = [
        line
        for line in verdict.details.splitlines()
        if line.startswith(MUST_FIX_LINE_PREFIX)
    ]
    assert len(counted) == 1


def test_a_decision_park_prints_the_stored_ordinal_and_heading(
    runner: CliRunner, tmp_path: Path
) -> None:
    _seed(tmp_path)
    verdict = _record(runner, tmp_path, _message(_finding("pick?", kind="decision")))
    stored = read_ledger(queue_row())
    assert stored is not None
    assert stored.decision_park is not None
    assert verdict.park_ordinal == stored.decision_park.ordinal == 1
    assert verdict.park_heading == "### Decision park 1"
    assert verdict.decision_item_ids == ["A1"]


def test_soundness_records_through_the_cli(runner: CliRunner, tmp_path: Path) -> None:
    _seed(tmp_path)
    findings = {
        "verdict": "MUST_FIX",
        "findings": [{"summary": "s", "consequence": "c", "suggested_fix": "f"}],
    }
    result = _run(
        runner,
        "record",
        "--plan",
        _file(tmp_path, "p.md", PLAN_A),
        "--station",
        "soundness",
        "--soundness-findings",
        _file(tmp_path, "s.json", json.dumps(findings)),
    )
    assert result.exit_code == 0, result.output
    assert (
        LedgerVerdict.model_validate_json(result.stdout).action.value == "plan_unsound"
    )


# --- reviewer-output precedence ---------------------------------------------------


def test_the_subagent_record_wins_over_the_file(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path, session_id="sess-1")
    seen: list[object] = []

    def final(session: object, plan_text: str, *, since: object) -> str:
        seen.append((session, plan_text, since))
        return _message()

    monkeypatch.setattr(plan_ledger_cli, "reviewer_final_message", final)
    result = _run(
        runner,
        "record",
        "--plan",
        _file(tmp_path, "plan-draft.md", PLAN_A),
        "--reviewer-output",
        str(tmp_path / "missing-reviewer-output.json"),
    )
    assert result.exit_code == 0, result.output
    verdict = LedgerVerdict.model_validate_json(result.stdout)
    assert verdict.action.value == "proceed"
    assert len(seen) == 1


def test_the_file_is_read_when_the_record_resolves_nothing(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path, session_id="sess-1")
    monkeypatch.setattr(
        plan_ledger_cli, "reviewer_final_message", lambda *_a, **_k: None
    )
    assert _record(runner, tmp_path, _message(_binding_gap())).action.value == "revise"


def test_a_row_without_a_session_reads_only_the_file(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path, session_id=None)

    def no_lookup(_prefix: object, **_kwargs: object) -> None:
        msg = "a row with no session id must not be looked up"
        raise AssertionError(msg)

    monkeypatch.setattr(plan_ledger_cli, "find_session_by_id", no_lookup)
    assert _record(runner, tmp_path, _message(_binding_gap())).action.value == "revise"


def test_neither_source_exits_one_naming_the_fallback(
    runner: CliRunner, tmp_path: Path
) -> None:
    _seed(tmp_path, session_id="sess-unknown", with_session=False)
    result = _run(runner, "record", "--plan", _file(tmp_path, "p.md", PLAN_A))
    assert result.exit_code == 1
    assert "--reviewer-output" in result.stderr
    assert result.stdout == ""


# --- revise and close ---------------------------------------------------------------


def test_revise_prints_the_receipt_and_its_friction(
    runner: CliRunner, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _record(runner, tmp_path, _message(_binding_gap()))
    (finding_id,) = _open()
    disputes = {
        "disputes": [
            {"id": finding_id, "evidence": "held"},
            {"id": "PF-other-1", "evidence": "x"},
        ]
    }
    receipt = _revise(
        runner, "--disputes", _file(tmp_path, "d.json", json.dumps(disputes))
    )
    assert receipt.disputed_ids == [finding_id]
    assert receipt.friction == [f"{PLAN_DISPUTE_IGNORED_PREFIX}{_ROLE} reason=unlisted"]
    assert receipt.revisions_used == 1


def test_revise_without_a_row_exits_one(runner: CliRunner) -> None:
    seed_queue([])
    result = _run(runner, "revise")
    assert result.exit_code == 1
    assert ACME_TICKET in result.stderr


@pytest.mark.parametrize("setup", ["none", "revise", "park"])
def test_close_refuses_without_a_clean_verdict(
    runner: CliRunner, tmp_path: Path, setup: str
) -> None:
    _seed(tmp_path)
    if setup == "revise":
        _record(runner, tmp_path, _message(_binding_gap()))
    elif setup == "park":
        _record(runner, tmp_path, _message(_finding("pick?", kind="decision")))
    result = _run(runner, "close")
    assert result.exit_code == 1
    assert "plan-ledger close refused" in result.stderr
    stored = read_ledger(queue_row())
    assert stored is None or not stored.completed


def test_close_completes_after_a_clean_record(
    runner: CliRunner, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _record(runner, tmp_path, _message())
    result = _run(runner, "close")
    assert result.exit_code == 0, result.output
    assert CloseReceipt.model_validate_json(result.stdout).completed
    stored = read_ledger(queue_row())
    assert stored is not None
    assert stored.completed


# --- the one ledger event (#4259), loop guard -----------------------------------------


def _new_events(before: int) -> list[tuple[OrchestratorEventType, object]]:
    return [(e.type, e.payload.get("action")) for e in read_events()[before:]]


def test_only_record_and_revise_emit_a_ledger_event(
    runner: CliRunner, tmp_path: Path
) -> None:
    _seed(tmp_path)
    before = len(read_events())
    plan = _file(tmp_path, "p.md", PLAN_A)
    assert _run(runner, "context", "--plan", plan).exit_code == 0
    assert _new_events(before) == []
    _record(runner, tmp_path, _message(_binding_gap()))
    _revise(runner)
    after_revise = len(read_events())
    assert _run(runner, "close").exit_code == 1
    assert len(read_events()) == after_revise
    resolved = _message(statuses=dict.fromkeys(_open(), "resolved"))
    _record(runner, tmp_path, resolved, _PLANS[1])
    after_record = len(read_events())
    assert _run(runner, "close").exit_code == 0
    assert len(read_events()) == after_record
    recorded = OrchestratorEventType.PLAN_LEDGER_RECORDED
    assert _new_events(before) == [
        (recorded, "review"),
        (recorded, "revision"),
        (recorded, "review"),
    ]


@pytest.mark.parametrize("sub", ["record", "revise", "close"])
def test_writes_refuse_while_the_loop_is_unsafe(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sub: str
) -> None:
    _seed(tmp_path)
    write_loop_record(commit=COMMIT_A)
    patch_checkout_identity(monkeypatch, commit=COMMIT_B)
    args = ["--plan", _file(tmp_path, "p.md", PLAN_A)] if sub == "record" else []
    if sub == "record":
        args += ["--reviewer-output", _file(tmp_path, "r.json", _message())]
    result = _run(runner, sub, *args)
    assert result.exit_code == 1
    assert "plan ledger" in result.stderr
    assert read_ledger(queue_row()) is None
