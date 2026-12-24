"""Guard tests: the Claude-native plan stage runs the ledger commands (RFC 0024 P8).

Steps 1f.2 to 1f.4 of ``.claude/commands/auto-dev-plan.md`` drive
``cw dev-queue plan-ledger {context,record,revise,close}`` on a dispatched
headless row, and gate on the ``record`` verdict's ``action``. Section windows
follow ``tests/test_plan_persistence.py``.
"""

from __future__ import annotations

import re

import pytest

from cw.contract_manifest import CLAUDE_ONLY_DENYLIST
from cw.plan_review import Disposition
from tests._shared.workflow_text import _cmd

_DOC = "auto-dev-plan.md"
_APPENDIX = "auto-dev-plan-appendix.md"
_STEP_1F2 = "**Step 1f.2 — Spawn the stale/missing stations:**"
_STEP_1F3 = "**Step 1f.3 — Gating:**"
_STEP_1F4 = "**Step 1f.4 — Plan revision"
_CODIFY = "**Codify lessons"
_CHECKPOINT = "**Headless only — checkpoint the revised draft (#1778).**"
_ASYNC_NOTE = "**Async dispatch note.**"
_STUB = "**Ticket-quote pre-pass (#1502).**"
_VERDICTS_INPUT = "**Mechanical ticket-quote verdicts:**"
_EACH_PROMPT = "**Each prompt must include:**"
_PARK_ROW = "- `ambiguities_pending_resolution` →"
_BLOCKED_ROW = "- `plan_review_deadlock`, `plan_review_unconverged`"
_ERROR_KIND_ROW = "- `error_kind` is the `action`"
_ELEMENT_IDS = (
    "plan.signoff-marker-check",
    "plan.blocking-findings-comment-rule",
    "plan.headless-only-checkpoint-revised-draft",
)


def _doc() -> str:
    return _cmd(_DOC)


def _between(start: str, end: str) -> str:
    content = _doc()
    begin = content.index(start)
    return content[begin : content.index(end, begin)]


def _step_1f2() -> str:
    return _between(_STEP_1F2, _STEP_1F3)


def _step_1f3() -> str:
    return _between(_STEP_1F3, _CODIFY)


def _step_1f4() -> str:
    return _between(_STEP_1F4, _CHECKPOINT)


def _windows() -> str:
    return _between(_STEP_1F2, _CHECKPOINT)


def _row(section: str, anchor: str) -> str:
    start = section.index(anchor)
    end = section.find("\n- ", start + 1)
    return section[start : end if end != -1 else len(section)]


@pytest.mark.parametrize("command", ["context", "record", "revise"])
def test_the_steps_call_each_ledger_command(command: str) -> None:
    assert f"cw dev-queue plan-ledger {command}" in _windows()


@pytest.mark.parametrize(
    "option",
    [
        "--plan",
        "--quote-verdicts",
        "--advisory",
        "--soundness-findings",
        "--park-comment",
        "--comment-out",
        "--disputes",
    ],
)
def test_the_steps_name_every_option(option: str) -> None:
    assert option in _windows()


def test_step_1f2_always_runs_the_pre_pass_and_passes_its_verdicts() -> None:
    section = _step_1f2()
    assert "run the Step 1f.2a pre-pass" in section
    assert "--quote-verdicts .cw/quote-verdicts.json" in section
    assert "The pre-pass always runs" in section
    assert "omit `--quote-verdicts` only when it is `unavailable`" in section
    assert "`--advisory` for the advisory run" in section
    assert "--station soundness --soundness-findings .cw/plan-soundness.json" in section


def test_step_1f2_keeps_its_pinned_text() -> None:
    section = _step_1f2()
    note = section[section.index(_ASYNC_NOTE) :][:1800]
    assert "Agent tool's subagent spawn only" in note
    assert "Worker Execution Discipline" in note
    stub = section[section.index(_STUB) :][:700]
    for phrase in (
        "Before each Plan Reviewer spawn",
        "every re-spawn after Step 1f.4",
        "`Step 1f.2a`",
        "auto-dev-plan-appendix.md",
    ):
        assert phrase in stub
    assert _VERDICTS_INPUT in section
    assert _EACH_PROMPT in section
    assert '`subagent_type: "Plan Reviewer", model: "sonnet"`' in section
    assert '`subagent_type: "Plan Soundness Reviewer", model: "sonnet"`' in section


def test_the_plan_reviewer_exception_follows_the_prompt_paragraph() -> None:
    section = _step_1f2()
    exception = section.index("Plan Reviewer exception (dispatched headless row)")
    assert section.index(_EACH_PROMPT) < exception < section.index(_VERDICTS_INPUT)
    line = section[exception : section.index("\n", exception)]
    assert "bare JSON" in line
    assert "`detail`" in line


@pytest.mark.parametrize("step", ["1f.2", "1f.3", "1f.4"])
def test_friction_tokens_go_verbatim_to_friction_highlights(step: str) -> None:
    section = {"1f.2": _step_1f2, "1f.3": _step_1f3, "1f.4": _step_1f4}[step]()
    assert "`friction`" in section
    assert re.search(r"`friction`[^.]*verbatim[^.]*`friction_highlights`", section)


def test_the_park_row_names_the_park_fields_and_writes_no_park() -> None:
    row = _row(_step_1f3(), _PARK_ROW)
    for field in ("`decision_items`", "`decision_item_ids`", "`park_heading`"):
        assert field in row
    assert "on its own line of the park comment" in row
    assert "never writes it" in row
    assert "No `stage.errored`" in row
    assert "record_decision_park" not in _doc()


def test_the_park_comment_says_how_to_name_an_answer() -> None:
    row = _row(_step_1f3(), _PARK_ROW)
    assert "start each answer's line with its item id (`<id>: <answer>`)" in row


def test_the_first_record_after_a_decision_park_requires_line_and_comment() -> None:
    section = _step_1f2()
    start = section.index("**Required on the first record after a decision park:**")
    rule = section[start : section.index("\n", start)]
    assert "`### Decision park <n>` line" in rule
    assert "`plan-stage-settled` line of each answered item" in rule
    assert "already written to `.cw/plan-draft.md`" in rule
    assert "and `--park-comment <file>`" in rule


def test_the_naming_rule_is_documented() -> None:
    rule = _between(
        "**Naming items in a decision-park answer.**",
        "**Decisions from an advisory run.**",
    )
    for phrase in (
        "On a one-item park such a resolution answers the item.",
        "lead each answer with the full item id",
        "`R2.A2` from the second park on",
        "A numbered heading (`## 1. Config key name`)",
        "names nothing",
        "answered by neither the resolution nor its settlement line",
    ):
        assert phrase in rule


def test_the_advisory_naming_rule_is_documented() -> None:
    rule = _between("**Decisions from an advisory run.**", "\n")
    assert "is in no decision park" in rule
    assert "`PF-<lineage>-<n>: <answer>`" in rule
    assert "An answer that does not name the id does not count." in rule


def test_the_blocked_row_emits_stage_errored_in_order() -> None:
    row = _row(_step_1f3(), _BLOCKED_ROW)
    steps = [
        "write the plan's current text",
        "post `comment` when non-empty",
        "set `blocker.details` to `details`",
        "append `friction` verbatim to `friction_highlights`",
        "emit `stage.errored`",
    ]
    positions = [row.index(step) for step in steps]
    assert positions == sorted(positions)
    assert "`s1_plan_reviewed`" in row


def test_the_error_kind_rule_matches_codex() -> None:
    section = _step_1f3()
    rule = _row(section, _ERROR_KIND_ROW)
    assert (
        "`plan_unsound` gives `plan_revision_failed` when the verdict's "
        "`revisions_used` is above 0" in rule
    )
    assert "a non-zero exit of `record` or `revise` exits" in rule
    assert "`context`" not in rule
    assert "no valid plan exits `plan_unreviewable` with `plan_revision_failed`" in rule
    assert "`plan-ledger` never emits stage events." in rule
    for kind in (
        "plan_review_deadlock",
        "plan_review_unconverged",
        "plan_unsound",
        "plan_revision_failed",
        "plan_unreviewable",
    ):
        assert f"`{kind}`" in section


def _line(text: str, anchor: str) -> str:
    start = text.index(anchor)
    return text[start : text.index("\n", start)]


def test_a_failed_context_still_spawns_the_reviewer() -> None:
    """#4397 R3, R5: on an advisory or a binding run, ``record`` decides."""
    rule = _line(
        _step_1f3(), "- A `context` failure at the Plan Reviewer spawn never exits"
    )
    for phrase in (
        "`plan_unreviewable`",
        "a non-zero exit, or a `plan ledger error class:` line on stderr",
        "`plan_ledger_context_unavailable: <class>` to `friction_highlights`",
        "still spawn the Plan Reviewer",
        "let `record` decide",
    ):
        assert phrase in rule


def test_a_failed_advisory_record_never_blocks() -> None:
    """#4397 R1, R2: noted in the park comment and in the friction."""
    rule = _line(_step_1f3(), "- On the advisory run, a non-zero exit of `record`")
    for phrase in (
        "does not exit `plan_unreviewable` or change the exit status",
        "`plan_ledger_not_recorded: <class>` to `friction_highlights`",
        "or `unknown` with no such line",
        "`### Advisory run failures` before `### Approval requested`",
        "`plan_ledger_context_unavailable:`",
        "`plan reviewer advisory output unusable:`",
    ):
        assert phrase in rule


def test_an_unavailable_ledger_is_never_no_open_items() -> None:
    """#4397: Step 1c.0 reads a decision park's open ids from ``context``."""
    rule = _line(_cmd(_APPENDIX), "**Park ordinal and item ids.**")
    for phrase in (
        "A non-zero exit of that `context`",
        "`plan ledger error class:` line on its stderr",
        "never that there are no open items",
        "exit `plan_unreviewable`",
    ):
        assert phrase in rule


def test_the_consolidated_park_lists_failures_before_the_approval() -> None:
    step = _line(
        _cmd(_APPENDIX),
        "3. Post ONE comment under the `## Pending Verification Scan` header",
    )
    assert (
        step.index("### Advisory plan-review findings")
        < step.index("### Advisory run failures")
        < step.index("### Approval requested")
    )


@pytest.mark.parametrize("action", [d.value for d in Disposition])
def test_the_action_table_names_every_disposition(action: str) -> None:
    assert f"`{action}`" in _step_1f3()


def test_close_runs_only_after_the_proceed_verdict_and_the_post() -> None:
    step_1g = _between("### Step 1g:", "## Stage 1 Completion")
    start = step_1g.index("**Then close the ledger")
    sentence = step_1g[start : step_1g.index("\n", start)]
    assert 'cw dev-queue plan-ledger close "$TICKET" -c "$CLIENT"' in sentence
    assert "only after the `proceed` verdict and this post" in sentence
    assert "refuses (exit 1)" in sentence


def test_the_blocking_findings_file_is_only_rendered_by_cw() -> None:
    content = _doc()
    rule = _between("**Blocking-findings comment rule (#1815).**", "*Dispatched")
    assert "`record --comment-out .cw/plan-blocking-findings.md`" in rule
    assert "--body-file .cw/plan-blocking-findings.md" in rule
    window = _windows()
    assert "via the **Write tool**" not in window[: window.index(_CODIFY)]
    assert content.count("record --comment-out .cw/plan-blocking-findings.md") == 1


def test_the_revision_hands_disputes_to_revise() -> None:
    section = _step_1f4()
    assert 'Re-spawn the **Plan** agent (`subagent_type: "Plan", model: "sonnet"`)' in (
        section
    )
    assert "`Dispute <id>: <evidence>`" in section
    assert "**Discoveries**" in section
    assert "--disputes .cw/plan-disputes.json" in section
    assert "`plan_revision_failed`" in section
    assert "three revisions per dispatch" in section


def test_soundness_record_never_runs_on_the_advisory_run() -> None:
    """#4395: Soundness rejects --advisory, so the advisory run skips its record."""
    section = _step_1f2()
    assert (
        "Soundness (never on the advisory run, which only collects its findings):"
    ) in section


def test_step_1f4_names_the_interactive_report_source() -> None:
    """#4395: an interactive run has no verdict; the reviewer's report is the source."""
    assert (
        "the verdict's `comment` (the verbatim findings; interactive: the"
        " reviewer's own report)"
    ) in _step_1f4()


def test_the_doc_carries_no_rule_id() -> None:
    assert not re.search(r"\bC\d\.\d", _windows())


@pytest.mark.parametrize(
    "retired", ["format-only cycle", "citation-only cycle", "citation-only mode"]
)
def test_no_one_shot_cycle_remains(retired: str) -> None:
    assert retired not in _doc()


def test_the_replacement_text_is_in_place() -> None:
    content = _doc()
    assert "in addition to every Step 1f.3 headless `blocked` exit write" in content
    assert "(independent axis)" in content
    assert "after any Step 1f.4 revision and after every" in content


@pytest.mark.parametrize("element", _ELEMENT_IDS)
def test_each_element_id_is_present_once(element: str) -> None:
    assert _cmd(_DOC, raw=True).count(f"<!-- el: {element} -->") == 1


def test_the_ranged_element_has_no_claude_only_word() -> None:
    raw = _cmd(_DOC, raw=True)
    begin = raw.index("<!-- el-begin: plan.headless-only-checkpoint-revised-draft -->")
    end = raw.index("<!-- el-end: plan.headless-only-checkpoint-revised-draft -->")
    ranged = raw[begin:end]
    for word in CLAUDE_ONLY_DENYLIST:
        assert word not in ranged, word
