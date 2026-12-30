"""The plan reviewer output instructions on both lanes (RFC 0024 P8)."""

from __future__ import annotations

from cw.codex_plan._stations import PLAN_REVIEWER_OUTPUT_INSTRUCTIONS
from cw.dev_queue.plan_station_evidence import PLAN_REVIEWER
from cw.plan_review import (
    PLAN_LEDGER_OUTPUT_INSTRUCTIONS,
    PLAN_REVIEWER_CLAUDE_OUTPUT_INSTRUCTIONS,
    PLAN_REVIEWER_FINDING_FIELDS,
    PLAN_RULES,
    STATION_OUTPUT_INSTRUCTIONS,
    render_rule_list,
)

#: The codex Plan Reviewer instruction as it stood before P8, byte for byte.
_PRE_MOVE_CODEX_TEXT = (
    "## Output\n"
    "\n"
    "You review the plan above; you do not edit it and you write no "
    "files. Return one JSON document matching the output schema: "
    "reviewer_role (your role name), status (ok, degraded or failed), "
    "detail (what you checked; required when there are no findings, "
    "and the reason when degraded or failed) and findings. Each "
    "finding has severity (MUST_FIX, SHOULD_FIX, DEBT, NIT or "
    "PRINCIPLE), file (the plan path .cw/plan.md, or the source path "
    "the finding is about), line_start and line_end (null when not "
    "anchored to a line), summary, consequence, suggested_fix, "
    "evidence and confidence (HIGH, MEDIUM or LOW). Use MUST_FIX only "
    "for a finding that must block the plan. Report an uncodified risk "
    "as SHOULD_FIX with a [RISK] prefix on its summary.\n"
    "\n"
    'Each finding also has check ("1" to "5"), category (Citation, '
    "Format-Only or Other), rule_id (one id from the closed list "
    "below, or null), rule_evidence and kind (gap, or decision when "
    "resolving it needs a choice the developer has not made). A "
    "MUST_FIX names the rule it applies, from the same check it "
    "declares. For a rule about content present in the plan, "
    "rule_evidence quotes the plan verbatim; for a missing section or "
    "entry, it states what is absent.\n"
    "\n"
    "## Closed rule list (version 2)\n"
    "\n"
    "This list is authoritative for rule ids, even where the Agent "
    "Specification above words or numbers its checks differently. cw "
    "does not supply the Mechanical ticket-quote verdicts input on "
    "this lane, so Check 5 is N/A.\n"
    "\n"
    '- C1.1: Plan says "updates description" without quoting the new '
    "text.\n"
    "- C1.2: Plan lists outputs as bare keys (`count`, `items`) "
    "without semantics.\n"
    '- C1.3: Plan references "the existing helper" without naming the '
    "file:line.\n"
    "- C1.4: Plan attaches to existing code (calls a function, reads a "
    "field, renders a template, instruments a call site) but omits the "
    "`## Touch-point Contract` section.\n"
    "- C1.5: A Touch-point Contract entry's `Read` quote is "
    "paraphrased, truncated past the point of proving the claim, or "
    "absent from the cited `file:line`.\n"
    "- C1.6: A Touch-point Contract entry's `Match` is CONFIRMED but "
    "the Read body contradicts the Plan asserts (false confirmation).\n"
    "- C1.7: A Touch-point Contract entry's `Match` is NOT_FOUND but "
    "the plan still depends on the asserted behavior downstream "
    "(planner flagged the gap and didn't revise).\n"
    "- C1.8: The prompt supplied a `## Binding Pre-flight Resolutions` "
    "section but the plan omits `## Pre-flight Resolution "
    "Conformance`.\n"
    "- C1.9: A binding resolution item has no conformance line "
    "(MISSING).\n"
    "- C1.10: A step reads or writes state that another process, session "
    "or stage also writes (a shared file, a queue row, a ledger, a cache, "
    "a tracker comment) and the plan does not name how it detects that "
    "the state moved since it last read it.\n"
    "- C2.1: Implementation file list is given but the matching test "
    "file list is missing (or vice versa).\n"
    "- C2.2: Plan references a different ticket's scope (\"also picks "
    'up GEN-XXXX") without that ticket being explicitly in scope.\n'
    '- C2.3: A file appears with justification "bug found during '
    'testing", "drive-by cleanup", or "related but separate" AND Step '
    "1c did not already surface and resolve that as an ambiguity.\n"
    "- C2.4: A file named in Phase 1 (tests) or Phase 2 "
    "(implementation) prose is missing from `## Files Modified` — the "
    "scope-conformance gate cannot see it there (#1881).\n"
    "- C3.1: Plan adds a test helper without naming the "
    "conftest/fixture file it lives in.\n"
    "- C3.2: A sibling test file in the same directory already has a "
    "helper with ≥60% overlap and the plan doesn't reference it.\n"
    "- C3.3: Plan creates a `conftest.py` but proposes to leave "
    'existing duplicate helpers in place "for later cleanup."\n'
    "- C4.1: Plan defines a new action/handler that doesn't list its "
    "audit/observability emissions.\n"
    "- C4.2: Any audit/log call passes a string ID (e.g., `org_id: "
    "str`) for a field whose peers in adjacent code pass the resolved "
    "object's attribute (e.g., `organization.name`).\n"
    '- C4.3: The plan\'s "data flow" section omits how identity context '
    "is resolved before logging.\n"
    "- C5.1: the supplied `Mechanical ticket-quote verdicts` list a "
    "non-empty `unmatched` array: emit one MUST_FIX finding per entry, "
    "category `Citation`, naming the exact `quote` string and its plan "
    "`line`.\n"
    "\n"
    "\n"
    "Also return statuses: a list of {id, status, cause}, with exactly "
    'one entry for every id listed under "Open findings", and [] when '
    "none is listed. status is open or resolved, with cause null. For "
    'an id listed under "Resolved findings" that a change has broken '
    "again, add an entry with status reopened and a cause naming that "
    "change; add no other entry for a resolved id. Mark a decision "
    "resolved only when the plan applies a choice recorded under "
    '"Operator Resolutions" or no longer needs one. Do not report a '
    "listed open id again as a finding. Each finding also has cause: "
    'null when its text is in a section listed under "Changed '
    'Sections" or there is no such list; otherwise say how a change '
    "broke that unchanged text, or null when no change did. cause "
    "never changes severity: report severity as you judge it.\n"
)

_CODEX_CHECK5 = "so Check 5 is N/A."
_CLAUDE_CHECK5 = (
    "cw supplies the Mechanical ticket-quote verdicts input on this lane: "
    "Check 5 applies to it, and you never re-verify a quote yourself. "
    "When that input says `unavailable`, Check 5 is N/A."
)


def test_the_codex_instruction_is_byte_identical_to_the_pre_move_text() -> None:
    assert PLAN_REVIEWER_OUTPUT_INSTRUCTIONS == _PRE_MOVE_CODEX_TEXT
    assert (
        STATION_OUTPUT_INSTRUCTIONS
        + "\n"
        + PLAN_REVIEWER_FINDING_FIELDS
        + render_rule_list("codex")
        + "\n\n"
        + PLAN_LEDGER_OUTPUT_INSTRUCTIONS
    ) == PLAN_REVIEWER_OUTPUT_INSTRUCTIONS


def test_the_claude_instruction_requires_bare_json_and_applies_check5() -> None:
    text = PLAN_REVIEWER_CLAUDE_OUTPUT_INSTRUCTIONS
    assert text.startswith(STATION_OUTPUT_INSTRUCTIONS)
    assert text.endswith(PLAN_LEDGER_OUTPUT_INSTRUCTIONS)
    for phrase in ("bare JSON", "no code fence", "no text before or after"):
        assert phrase in text
    assert "friction and your health check in detail" in text
    assert render_rule_list("claude") in text
    assert _CLAUDE_CHECK5 in text
    assert _CODEX_CHECK5 not in text
    for rule_id, rule in PLAN_RULES.items():
        assert f"- {rule_id}: {rule.bullet_prefix}" in text


def test_the_claude_instruction_names_the_exact_reviewer_role() -> None:
    phrase = f'reviewer_role to exactly "{PLAN_REVIEWER}"'
    assert phrase in PLAN_REVIEWER_CLAUDE_OUTPUT_INSTRUCTIONS
    assert phrase not in PLAN_REVIEWER_OUTPUT_INSTRUCTIONS


def test_the_rule_list_check5_line_is_lane_keyed() -> None:
    codex = render_rule_list("codex")
    claude = render_rule_list("claude")
    assert _CODEX_CHECK5 in codex
    assert _CLAUDE_CHECK5 not in codex
    assert _CLAUDE_CHECK5 in claude
    assert codex.replace(
        "cw does not supply the Mechanical ticket-quote verdicts input on this "
        "lane, so Check 5 is N/A.",
        "",
    ) == claude.replace(_CLAUDE_CHECK5, "")
