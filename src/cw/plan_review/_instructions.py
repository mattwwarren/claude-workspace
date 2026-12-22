"""The plan review stations' output instructions (RFC 0024 P8).

The shared station instruction and the ledger instruction are lane-neutral;
the codex stations compose their own Plan Reviewer constant from them, and
the Claude-native lane uses :data:`PLAN_REVIEWER_CLAUDE_OUTPUT_INSTRUCTIONS`.
"""

from __future__ import annotations

from typing import Final

from cw.dev_queue.plan_station_evidence import PLAN_REVIEWER
from cw.plan_review._plan_rules import render_rule_list

#: The fixed output instruction every station prompt ends with; the Plan
#: Reviewer's prompt extends it on both lanes.
STATION_OUTPUT_INSTRUCTIONS: Final = (
    "## Output\n\n"
    "You review the plan above; you do not edit it and you write no files. "
    "Return one JSON document matching the output schema: reviewer_role (your "
    "role name), status (ok, degraded or failed), detail (what you checked; "
    "required when there are no findings, and the reason when degraded or "
    "failed) and findings. Each finding has severity (MUST_FIX, SHOULD_FIX, "
    "DEBT, NIT or PRINCIPLE), file (the plan path .cw/plan.md, or the source "
    "path the finding is about), line_start and line_end (null when not "
    "anchored to a line), summary, consequence, suggested_fix, evidence and "
    "confidence (HIGH, MEDIUM or LOW). Use MUST_FIX only for a finding that "
    "must block the plan. Report an uncodified risk as SHOULD_FIX with a "
    "[RISK] prefix on its summary.\n"
)

#: The ledger part of the Plan Reviewer's output instruction (#4254).
PLAN_LEDGER_OUTPUT_INSTRUCTIONS: Final = (
    "Also return statuses: a list of {id, status, cause}, with exactly one "
    'entry for every id listed under "Open findings", and [] when none is '
    "listed. status is open or resolved, with cause null. For an id listed "
    'under "Resolved findings" that a change has broken again, add an entry '
    "with status reopened and a cause naming that change; add no other entry "
    "for a resolved id. Mark a decision resolved only when the plan applies a "
    'choice recorded under "Operator Resolutions" or no longer needs one. Do '
    "not report a listed open id again as a finding. Each finding also has "
    "cause: null when its text is "
    'in a section listed under "Changed Sections" or there is no such list; '
    "otherwise say how a change broke that unchanged text, or null when no "
    "change did. cause never changes severity: report severity as you judge "
    "it.\n"
)

#: The Plan Reviewer's own finding fields, shared by both lanes.
PLAN_REVIEWER_FINDING_FIELDS: Final = (
    'Each finding also has check ("1" to "5"), category (Citation, Format-Only '
    "or Other), rule_id (one id from the closed list below, or null), "
    "rule_evidence and kind (gap, or decision when resolving it needs a choice "
    "the developer has not made). A MUST_FIX names the rule it applies, from "
    "the same check it declares. For a rule about content present in the plan, "
    "rule_evidence quotes the plan verbatim; for a missing section or entry, "
    "it states what is absent.\n\n"
)

#: The Claude lane has no output-schema flag, so its reviewer is told the
#: final message is bare JSON; a fenced or prose-wrapped one fails closed.
CLAUDE_BARE_JSON_RULE: Final = (
    "There is no output-schema flag on this lane: your final message is that "
    "one JSON document and nothing else, bare JSON with no code fence and no "
    "text before or after it. Put any friction and your health check in "
    "detail; there is no other channel. cw parses the message with a strict "
    "JSON parser and refuses a review it cannot parse."
)

#: The Claude lane's prompt has no role heading, so the exact string
#: ``record`` checks ``reviewer_role`` against is stated here (#4464).
_CLAUDE_ROLE_RULE: Final = (
    f'Set reviewer_role to exactly "{PLAN_REVIEWER}". That is your role name, '
    "not your agent file name; cw refuses any other value.\n"
)

#: The Plan Reviewer's output instruction on the Claude-native lane, appended
#: to its prompt by ``cw dev-queue plan-ledger context``.
PLAN_REVIEWER_CLAUDE_OUTPUT_INSTRUCTIONS: Final = (
    STATION_OUTPUT_INSTRUCTIONS
    + "\n"
    + CLAUDE_BARE_JSON_RULE
    + "\n"
    + _CLAUDE_ROLE_RULE
    + PLAN_REVIEWER_FINDING_FIELDS
    + render_rule_list("claude")
    + "\n\n"
    + PLAN_LEDGER_OUTPUT_INSTRUCTIONS
)


__all__ = [
    "CLAUDE_BARE_JSON_RULE",
    "PLAN_LEDGER_OUTPUT_INSTRUCTIONS",
    "PLAN_REVIEWER_CLAUDE_OUTPUT_INSTRUCTIONS",
    "PLAN_REVIEWER_FINDING_FIELDS",
    "STATION_OUTPUT_INSTRUCTIONS",
]
