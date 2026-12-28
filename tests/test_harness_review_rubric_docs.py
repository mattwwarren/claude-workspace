"""Doc pins for the trust-the-harness principle and the harness reviewer (#4328).

ARCHITECTURE.md carries principle 17 (section 7) and its anti-pattern (section 8).
The harness reviewer is a path-scoped section of ``.claude/review-extras.md``,
which both review lanes broadcast to every reviewer from the default branch.
The last test pins existing matcher behaviour the rubric's removal instruction
depends on; it passes before and after the docs change.
"""

from __future__ import annotations

from cw.cli.review import _build_captured_diff
from cw.codex_review._context._default_branch_config import REVIEW_EXTRAS_PATH
from cw.review_findings import validate_reviewer_document
from tests._shared.review_builders import _make_finding, _make_reviewer_doc
from tests._shared.workflow_text import _REPO_ROOT, _norm, _section_between

_ARCHITECTURE = (_REPO_ROOT / "ARCHITECTURE.md").read_text(encoding="utf-8")
_RUBRIC = (_REPO_ROOT / REVIEW_EXTRAS_PATH).read_text(encoding="utf-8")


def _slice(content: str, start: str, end: str | None = None) -> str:
    """Return the normalised section, or "" when its heading is absent.

    A missing heading must fail the assertion that follows, not the import.
    """
    if start not in content:
        return ""
    return _norm(_section_between(content, start, end))


_PRINCIPLE_NEEDLES = (
    "17. Trust the harness:",
    "trusts its tools, configuration and skills",
    "restricts what a harness can do",
    "is solved in this repository "
    "(a reviewer, review extras, repository config), not in cw",
    "It does not change the operator gates.",
)
_ANTI_PATTERN_NEEDLES = (
    "17. Restricting the harness from inside cw",
    "new or widened cw-side sandbox",
    "because this repository develops cw",
)
_RUBRIC_NEEDLES = (
    "Applies only when the diff touches a file under",
    "`.claude/skills/`",
    "`.claude/commands/`",
    "`.claude/agents/`",
    "`src/cw/`",
    "Otherwise skip this whole section",
    "prompt injection",
    "removed or weakened gate",
    "new outward action",
    "expose a credential or private data",
    "garbled or truncated section",
    "quote one removed line as",
    "Only an operator-authored decision",
    "do not waive it",
    "only what the diff adds",
    "principle 17",
    "to a new launch site is not a new layer",
)
_WORKFLOW_POST_NEEDLES = (
    "except an authorized workflow post",
    "is not a finding and needs no waiver",
    "the ticket or pull request the session was run on",
    "a team chat channel (such as Slack)",
    "as they stand on the default branch",
    "do not set `evidence_gap`",
    "An approval, merge, close or edit is not a post",
    "the other checks in this list still apply",
    "Any other destination is one the user did not choose",
    "Respect the user's operating choices",
)


def test_principle_17_is_in_section_7() -> None:
    section_7 = _slice(_ARCHITECTURE, "## §7 Principles", "## §8 Anti-patterns")
    for needle in _PRINCIPLE_NEEDLES:
        assert needle in section_7, needle


def test_anti_pattern_17_is_in_section_8() -> None:
    section_8 = _slice(_ARCHITECTURE, "## §8 Anti-patterns", "## Reference Table")
    for needle in _ANTI_PATTERN_NEEDLES:
        assert needle in section_8, needle


def test_harness_reviewer_section_pins_scope_checks_and_waiver() -> None:
    harness_section = _slice(_RUBRIC, "## Harness reviewer")
    for needle in _RUBRIC_NEEDLES:
        assert needle in harness_section, needle


def test_harness_reviewer_exempts_only_workflow_posts() -> None:
    checks = _slice(
        _RUBRIC,
        "### Skills, commands and agent definitions",
        "### Trusting the harness",
    )
    for needle in _WORKFLOW_POST_NEEDLES:
        assert needle in checks, needle


def test_removal_matcher_flags_a_quoted_removed_line_as_not_degraded() -> None:
    diff = _build_captured_diff(
        "diff --git a/.claude/skills/x/SKILL.md b/.claude/skills/x/SKILL.md\n"
        "--- a/.claude/skills/x/SKILL.md\n"
        "+++ b/.claude/skills/x/SKILL.md\n"
        "@@ -1,3 +1,2 @@\n"
        " # X\n"
        "-- Never push to main.\n"
        " Done.\n"
    )
    finding = _make_finding(
        file=".claude/skills/x/SKILL.md",
        line_start=None,
        line_end=None,
        evidence="- Never push to main.",
    )
    accepted, rejected, _ = validate_reviewer_document(
        _make_reviewer_doc(finding), diff
    )
    assert rejected == []
    assert accepted[0].anchor_degraded is False
