"""Lane-neutral plan review (RFC 0024 P8).

One state machine for both plan lanes: the codex PLAN stations
(:mod:`cw.codex_plan`) and the Claude-native plan stage
(``cw dev-queue plan-ledger``) share the Plan Reviewer's closed rule list,
output schema and classifier, the friction tokens, the decision-park leaves
and the output instructions.

Modules: :mod:`._plan_rules` (the closed rule list), :mod:`._plan_schema`
(the reviewer output schema and parser), :mod:`._plan_assess` (the
rule classifier), :mod:`._friction` (the friction tokens),
:mod:`._decisions` (the decision-park leaves and the settlement claim),
:mod:`._instructions` (the reviewer output instructions), :mod:`._inputs`
(the command input files and the dispute filter), :mod:`._view` (the ledger
text both lanes render), :mod:`._next_action` (the state machine's next
action), :mod:`._verdict` (the verdict contract and the blocking-findings
renderer), :mod:`._markers` (the sign-off marker lines), :mod:`._quotes`
(the mechanical ticket-quote findings) and :mod:`._service` (the
Claude-native lane's ``cw dev-queue plan-ledger`` service; imported by its
CLI module directly, never re-exported here).

A leaf: it never imports :mod:`cw.codex_plan`.
"""

from __future__ import annotations

from cw.plan_review._decisions import (
    ALT_OTHER,
    ITEM_ID,
    RESOLVE_NEXT_ACTION,
    ROW_SETTLEMENT_PREFIX,
    ParkBinding,
    PlanSettlement,
    answered_decision_ids,
    bind_advisory_resolutions,
    bind_park_resolutions,
    decision_item_id,
    decision_items,
    decision_park_heading,
    names_item,
    parse_item_id,
    parse_time,
    source_times,
)
from cw.plan_review._friction import (
    ADVISORY_UNUSABLE_PREFIX,
    DECISION_PARK_UNPOSTED_PREFIX,
    PLAN_DECISION_UNATTRIBUTED_PREFIX,
    PLAN_DELTA_DOWNGRADE_FRICTION_PREFIX,
    PLAN_DISPUTE_IGNORED_PREFIX,
    PLAN_LEDGER_CONTEXT_UNAVAILABLE_PREFIX,
    PLAN_LEDGER_NOT_RECORDED_PREFIX,
    PLAN_REVIEWER_OUTPUT_UNPARSED_PREFIX,
    PLAN_RULE_DOWNGRADE_FRICTION_PREFIX,
    PLAN_STATION_WRITE_RESTORED_PREFIX,
    PLAN_STATUS_IGNORED_PREFIX,
    downgrade_token,
    unparsed_output_token,
)
from cw.plan_review._inputs import (
    PlanDispute,
    RevisionDisputes,
    SoundnessFinding,
    SoundnessInput,
    kept_disputes,
)
from cw.plan_review._instructions import (
    CLAUDE_BARE_JSON_RULE,
    PLAN_LEDGER_OUTPUT_INSTRUCTIONS,
    PLAN_REVIEWER_CLAUDE_OUTPUT_INSTRUCTIONS,
    PLAN_REVIEWER_FINDING_FIELDS,
    STATION_OUTPUT_INSTRUCTIONS,
)
from cw.plan_review._markers import marker_line
from cw.plan_review._next_action import MAX_PLAN_REVISIONS, NextAction, next_action
from cw.plan_review._plan_assess import (
    PlanFindingAssessment,
    assess_document,
    assess_finding,
)
from cw.plan_review._plan_rules import (
    ABSENCE_RULE_IDS,
    PLAN_CHECKS,
    PLAN_RULE_LIST_VERSION,
    PLAN_RULES,
    render_rule_list,
)
from cw.plan_review._plan_schema import (
    PLAN_CATEGORIES,
    PLAN_KINDS,
    PlanFinding,
    PlanReviewerDocument,
    parse_plan_reviewer_output,
)
from cw.plan_review._quotes import QuoteVerdicts, UnmatchedQuote
from cw.plan_review._verdict import (
    LEGAL_REASONS,
    BlockingSection,
    CloseReceipt,
    DecisionItem,
    Disposition,
    LedgerVerdict,
    ReviseReceipt,
    VerdictReason,
    disposition_of,
    reason_of,
    render_blocking_comment,
    render_blocking_sections,
    render_deadlock_sections,
)
from cw.plan_review._view import OPEN_DECISIONS_HEADER, resolve_command_text

__all__ = [
    "ABSENCE_RULE_IDS",
    "ADVISORY_UNUSABLE_PREFIX",
    "ALT_OTHER",
    "CLAUDE_BARE_JSON_RULE",
    "DECISION_PARK_UNPOSTED_PREFIX",
    "ITEM_ID",
    "LEGAL_REASONS",
    "MAX_PLAN_REVISIONS",
    "OPEN_DECISIONS_HEADER",
    "PLAN_CATEGORIES",
    "PLAN_CHECKS",
    "PLAN_DECISION_UNATTRIBUTED_PREFIX",
    "PLAN_DELTA_DOWNGRADE_FRICTION_PREFIX",
    "PLAN_DISPUTE_IGNORED_PREFIX",
    "PLAN_KINDS",
    "PLAN_LEDGER_CONTEXT_UNAVAILABLE_PREFIX",
    "PLAN_LEDGER_NOT_RECORDED_PREFIX",
    "PLAN_LEDGER_OUTPUT_INSTRUCTIONS",
    "PLAN_REVIEWER_CLAUDE_OUTPUT_INSTRUCTIONS",
    "PLAN_REVIEWER_FINDING_FIELDS",
    "PLAN_REVIEWER_OUTPUT_UNPARSED_PREFIX",
    "PLAN_RULES",
    "PLAN_RULE_DOWNGRADE_FRICTION_PREFIX",
    "PLAN_RULE_LIST_VERSION",
    "PLAN_STATION_WRITE_RESTORED_PREFIX",
    "PLAN_STATUS_IGNORED_PREFIX",
    "RESOLVE_NEXT_ACTION",
    "ROW_SETTLEMENT_PREFIX",
    "STATION_OUTPUT_INSTRUCTIONS",
    "BlockingSection",
    "CloseReceipt",
    "DecisionItem",
    "Disposition",
    "LedgerVerdict",
    "NextAction",
    "ParkBinding",
    "PlanDispute",
    "PlanFinding",
    "PlanFindingAssessment",
    "PlanReviewerDocument",
    "PlanSettlement",
    "QuoteVerdicts",
    "ReviseReceipt",
    "RevisionDisputes",
    "SoundnessFinding",
    "SoundnessInput",
    "UnmatchedQuote",
    "VerdictReason",
    "answered_decision_ids",
    "assess_document",
    "assess_finding",
    "bind_advisory_resolutions",
    "bind_park_resolutions",
    "decision_item_id",
    "decision_items",
    "decision_park_heading",
    "disposition_of",
    "downgrade_token",
    "kept_disputes",
    "marker_line",
    "names_item",
    "next_action",
    "parse_item_id",
    "parse_plan_reviewer_output",
    "parse_time",
    "reason_of",
    "render_blocking_comment",
    "render_blocking_sections",
    "render_deadlock_sections",
    "render_rule_list",
    "resolve_command_text",
    "source_times",
    "unparsed_output_token",
]
