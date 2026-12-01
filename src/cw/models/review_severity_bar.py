"""Canonical severity bar for review findings (#3996, RFC 0017 D-6/D-7/D-9).

Leaf module with no imports: the Codex and OpenCode prompt builders import
these constants, and the Markdown prompts carry a byte-identical copy that
``tests/test_review_severity_bar.py`` pins. Change the wording here, then the
copies in ``.claude/commands/auto-dev-review.md`` and ``review.md``.
"""

from typing import Final

REVIEW_SEVERITY_BAR: Final[str] = (
    "Severity bar (#3996): `SHOULD_FIX` requires a concrete wrong behavior "
    "together with its trigger, or an unmet explicit requirement (ticket, "
    "plan, operator or specification). A finding with neither is `NIT`, and a "
    "`NIT` is never deferred or filed. Naming, DRY, complexity, docstrings, "
    "scope creep, optional tests and unmeasured performance are `NIT` on their "
    "own. A failing configured gate (coverage, lint, type check) is an unmet "
    "explicit requirement; it and a test the ticket or plan requires keep their "
    "severity, and a test nobody requested is `NIT`. `MUST_FIX`, and required "
    "coverage and acceptance findings, are unchanged. This bar overrides any "
    "other `SHOULD_FIX` grading in a reviewer specification. It does not apply "
    "to engine findings from a repo's own review skill, whose severity that "
    "repo defines."
)

REVIEW_TRIGGER_IN_CONSEQUENCE: Final[str] = (
    "State a `SHOULD_FIX` finding's trigger and wrong behavior, or the unmet "
    "requirement, in `consequence`; if you cannot, grade it `NIT`."
)
