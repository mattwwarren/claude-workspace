"""The Plan Reviewer's closed rule list (#4246, RFC 0024 P2).

Each ``**Reject (MUST_FIX) if:**`` bullet of the repo's
``.claude/agents/plan-reviewer.md`` gets a positional id, ``C<check>.<n>``,
pinned here as code. The codex Plan Reviewer station injects
:func:`render_rule_list` into its prompt and names one of these ids on every
``MUST_FIX`` finding; :mod:`cw.plan_review._plan_assess` reads the id back.

The table is versioned: a test pins its digest per
:data:`PLAN_RULE_LIST_VERSION`, and another pins it one-to-one against the
repo spec, so an edit to either side fails until both move together.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal

if TYPE_CHECKING:
    from collections.abc import Mapping


@dataclass(frozen=True)
class PlanRule:
    """One reject bullet: the check it belongs to and its verbatim text."""

    check: str
    bullet_prefix: str


#: Bumped whenever :data:`PLAN_RULES` changes; recorded in every sidecar.
PLAN_RULE_LIST_VERSION: Final = 2

#: The checks a Plan Reviewer finding may declare.
PLAN_CHECKS: Final = ("1", "2", "3", "4", "5")

PLAN_RULES: Final[Mapping[str, PlanRule]] = MappingProxyType(
    {
        "C1.1": PlanRule(
            "1", 'Plan says "updates description" without quoting the new text.'
        ),
        "C1.2": PlanRule(
            "1",
            "Plan lists outputs as bare keys (`count`, `items`) without semantics.",
        ),
        "C1.3": PlanRule(
            "1",
            'Plan references "the existing helper" without naming the file:line.',
        ),
        "C1.4": PlanRule(
            "1",
            "Plan attaches to existing code (calls a function, reads a field, "
            "renders a template, instruments a call site) but omits the "
            "`## Touch-point Contract` section.",
        ),
        "C1.5": PlanRule(
            "1",
            "A Touch-point Contract entry's `Read` quote is paraphrased, "
            "truncated past the point of proving the claim, or absent from the "
            "cited `file:line`.",
        ),
        "C1.6": PlanRule(
            "1",
            "A Touch-point Contract entry's `Match` is CONFIRMED but the Read "
            "body contradicts the Plan asserts (false confirmation).",
        ),
        "C1.7": PlanRule(
            "1",
            "A Touch-point Contract entry's `Match` is NOT_FOUND but the plan "
            "still depends on the asserted behavior downstream (planner flagged "
            "the gap and didn't revise).",
        ),
        "C1.8": PlanRule(
            "1",
            "The prompt supplied a `## Binding Pre-flight Resolutions` section "
            "but the plan omits `## Pre-flight Resolution Conformance`.",
        ),
        "C1.9": PlanRule(
            "1", "A binding resolution item has no conformance line (MISSING)."
        ),
        "C1.10": PlanRule(
            "1",
            "A step reads or writes state that another process, session or "
            "stage also writes (a shared file, a queue row, a ledger, a cache, "
            "a tracker comment) and the plan does not name how it detects that "
            "the state moved since it last read it.",
        ),
        "C2.1": PlanRule(
            "2",
            "Implementation file list is given but the matching test file list "
            "is missing (or vice versa).",
        ),
        "C2.2": PlanRule(
            "2",
            "Plan references a different ticket's scope (\"also picks up "
            'GEN-XXXX") without that ticket being explicitly in scope.',
        ),
        "C2.3": PlanRule(
            "2",
            'A file appears with justification "bug found during testing", '
            '"drive-by cleanup", or "related but separate" AND Step 1c did not '
            "already surface and resolve that as an ambiguity.",
        ),
        "C2.4": PlanRule(
            "2",
            "A file named in Phase 1 (tests) or Phase 2 (implementation) prose "
            "is missing from `## Files Modified` — the scope-conformance "
            "gate cannot see it there (#1881).",
        ),
        "C3.1": PlanRule(
            "3",
            "Plan adds a test helper without naming the conftest/fixture file "
            "it lives in.",
        ),
        "C3.2": PlanRule(
            "3",
            "A sibling test file in the same directory already has a helper "
            "with ≥60% overlap and the plan doesn't reference it.",
        ),
        "C3.3": PlanRule(
            "3",
            "Plan creates a `conftest.py` but proposes to leave existing "
            'duplicate helpers in place "for later cleanup."',
        ),
        "C4.1": PlanRule(
            "4",
            "Plan defines a new action/handler that doesn't list its "
            "audit/observability emissions.",
        ),
        "C4.2": PlanRule(
            "4",
            "Any audit/log call passes a string ID (e.g., `org_id: str`) for a "
            "field whose peers in adjacent code pass the resolved object's "
            "attribute (e.g., `organization.name`).",
        ),
        "C4.3": PlanRule(
            "4",
            'The plan\'s "data flow" section omits how identity context is '
            "resolved before logging.",
        ),
        "C5.1": PlanRule(
            "5",
            "the supplied `Mechanical ticket-quote verdicts` list a non-empty "
            "`unmatched` array: emit one MUST_FIX finding per entry, category "
            "`Citation`, naming the exact `quote` string and its plan `line`.",
        ),
    }
)

#: Rules about something missing from the plan: their ``rule_evidence``
#: states the absence, so it is held to the length test only.
ABSENCE_RULE_IDS: Final = frozenset(
    {"C1.4", "C1.8", "C1.9", "C1.10", "C2.1", "C2.2", "C3.1", "C4.1", "C4.3"}
)


#: The Check 5 sentence per plan lane: codex gets no mechanical ticket-quote
#: verdicts, the Claude lane does (``cw dev-queue plan-ledger``).
_CHECK5_SENTENCE: Final[Mapping[str, str]] = MappingProxyType(
    {
        "codex": "cw does not supply the Mechanical ticket-quote verdicts input "
        "on this lane, so Check 5 is N/A.",
        "claude": "cw supplies the Mechanical ticket-quote verdicts input on this "
        "lane: Check 5 applies to it, and you never re-verify a quote yourself. "
        "When that input says `unavailable`, Check 5 is N/A.",
    }
)


def render_rule_list(lane: Literal["codex", "claude"]) -> str:
    """The closed rule list the Plan Reviewer prompt carries on *lane*."""
    lines = [
        f"## Closed rule list (version {PLAN_RULE_LIST_VERSION})",
        "",
        "This list is authoritative for rule ids, even where the Agent "
        "Specification above words or numbers its checks differently. "
        + _CHECK5_SENTENCE[lane],
        "",
    ]
    lines.extend(
        f"- {rule_id}: {rule.bullet_prefix}" for rule_id, rule in PLAN_RULES.items()
    )
    return "\n".join(lines) + "\n"


__all__ = [
    "ABSENCE_RULE_IDS",
    "PLAN_CHECKS",
    "PLAN_RULES",
    "PLAN_RULE_LIST_VERSION",
    "PlanRule",
    "render_rule_list",
]
