"""Shrink-only ratchet on ticket references in shipped skill and command docs (#4109).

Every ``*.md`` under ``.claude/commands/`` and ``.claude/skills/`` ships to each
operator and loads into each worker's context, so internal project history
(ticket numbers) in those docs is noise on every run. ``_PINS`` records each
doc's current count. A count that rises fails (never raise a pin: move the
history to the commit, PR, CHANGELOG, an ADR or the tracker). A count that
falls also fails until its pin is lowered, so the ratchet can only tighten.
Docs absent from ``_PINS`` are pinned at zero.

The rule itself is stated for reviewers in ``.claude/review-extras.md``, which
every codex role and both Claude review lanes receive verbatim.
"""

from __future__ import annotations

import re
from typing import Final

from cw.codex_review import _build_reviewer_prompt
from cw.codex_review._context import _REVIEWER_ROLE_AGENT_FILES
from cw.codex_review._context._default_branch_config import REVIEW_EXTRAS_PATH
from tests._shared.review_builders import _make_diff
from tests._shared.workflow_text import (
    _COMMANDS_ROOT,
    _REPO_ROOT,
    _SKILLS_ROOT,
)

# A ticket reference: ``#NN`` (two or more digits, so ``#1`` ordinals and
# markdown headings are not counted), ``GH-N``, or a tracker ``/issues/N`` or
# ``/pull/N`` URL. ``(?<!&)`` skips HTML numeric entities such as ``&#123;``.
_TICKET_REF: Final = re.compile(r"(?<!&)#\d{2,}\b|\bGH-\d+\b|/(?:issues|pull)/\d+\b")

_RULE_FILE: Final = ".claude/review-extras.md"

# Per-doc ceilings, keyed by repo-relative posix path. Only nonzero docs are
# listed; a missing key means zero. Measured with ``_TICKET_REF`` on the tree.
_PINS: Final[dict[str, int]] = {
    ".claude/commands/auto-dev-finalize-appendix.md": 32,
    ".claude/commands/auto-dev-finalize.md": 125,
    ".claude/commands/auto-dev-impl-appendix.md": 55,
    ".claude/commands/auto-dev-impl.md": 63,
    ".claude/commands/auto-dev-intake-appendix.md": 10,
    ".claude/commands/auto-dev-intake.md": 17,
    ".claude/commands/auto-dev-plan-appendix.md": 23,
    ".claude/commands/auto-dev-plan.md": 132,
    ".claude/commands/auto-dev-review-appendix.md": 35,
    ".claude/commands/auto-dev-review.md": 134,
    ".claude/commands/auto-dev.md": 130,
    ".claude/commands/orchestrate-phase.md": 1,
    ".claude/commands/post-review.md": 1,
    ".claude/commands/prep-pr.md": 15,
    ".claude/commands/review-monitor.md": 16,
    ".claude/commands/review-sweep.md": 3,
    ".claude/commands/review.md": 3,
    ".claude/commands/session-done.md": 2,
    ".claude/commands/setup.md": 2,
    ".claude/commands/ship-it.md": 6,
    ".claude/skills/adopt-pr/SKILL.md": 4,
    ".claude/skills/cw-fanout/SKILL.md": 17,
    ".claude/skills/cw-followup/SKILL.md": 26,
    ".claude/skills/cw-followup/references/no-sentinel-patterns.md": 5,
    ".claude/skills/cw-orchestration/SKILL.md": 24,
    ".claude/skills/cw-queue-peek/SKILL.md": 11,
    ".claude/skills/cw-session-watch/SKILL.md": 6,
    ".claude/skills/cw-smoke-test/SKILL.md": 17,
    ".claude/skills/cw-validate-result/SKILL.md": 11,
    ".claude/skills/cw-validate-result/references/no-sentinel-patterns.md": 5,
    ".claude/skills/harden-ticket/SKILL.md": 20,
    ".claude/skills/harden-ticket/references/multi-task-plan-hardening.md": 4,
    ".claude/skills/harden-ticket/references/sweep-checklist-cases.md": 16,
    ".claude/skills/orchestrate-sprint/SKILL.md": 8,
    ".claude/skills/sprint-buildout/SKILL.md": 8,
}


def count_ticket_refs(text: str) -> int:
    """Return the number of ticket-reference occurrences in *text*."""
    return len(_TICKET_REF.findall(text))


def _scanned_docs() -> dict[str, str]:
    """Map each shipped skill/command doc's repo-relative path to its text."""
    docs: dict[str, str] = {}
    for root in (_COMMANDS_ROOT, _SKILLS_ROOT):
        for path in sorted(root.rglob("*.md")):
            rel = path.relative_to(_REPO_ROOT).as_posix()
            docs[rel] = path.read_text(encoding="utf-8")
    return docs


def pin_violations(counts: dict[str, int], pins: dict[str, int]) -> list[str]:
    """Compare measured *counts* with *pins*; return one message per violation.

    A doc absent from *counts* has no pin to check, but a pin naming it is stale.
    """
    problems: list[str] = []
    for rel, count in sorted(counts.items()):
        pin = pins.get(rel, 0)
        if count > pin:
            problems.append(
                f"{rel}: {count} ticket refs, pin is {pin}. Remove the refs; history "
                "belongs in the commit message, PR description, CHANGELOG.md, an ADR "
                "or the tracker. Never raise a pin."
            )
        elif count < pin:
            problems.append(
                f"{rel}: {count} ticket refs, pin is {pin}. Lower the pin to {count} "
                "so the ratchet holds."
            )
    for rel in sorted(pins):
        if rel not in counts:
            problems.append(f"{rel}: stale pin entry ({pins[rel]}), doc is not scanned")
        elif pins[rel] <= 0:
            problems.append(
                f"{rel}: pin {pins[rel]} must be positive; drop the entry for zero"
            )
    return problems


# --- counting rule -------------------------------------------------------------


def test_count_ticket_refs_table() -> None:
    cases = [
        ("fix (#123/#456)", 2),
        ("claude-workspace#183", 1),
        ("&#123;", 0),
        ("fill:#1e3a5f", 0),
        ("Step #1", 0),
        ("# Heading", 0),
        ("[x](a.md#5a-branch)", 0),
        ("/pull/42", 1),
        ("GH-12", 1),
        ("RFC 0022 ADR-0006 SHA-256", 0),
    ]
    for text, expected in cases:
        assert count_ticket_refs(text) == expected, text


# --- ratchet over the real tree -------------------------------------------------


def test_no_shipped_doc_exceeds_or_outruns_its_pin() -> None:
    counts = {rel: count_ticket_refs(text) for rel, text in _scanned_docs().items()}
    counts = {rel: n for rel, n in counts.items() if n}
    assert pin_violations(counts, _PINS) == []


def test_pin_scan_is_not_vacuous() -> None:
    docs = _scanned_docs()
    assert ".claude/commands/auto-dev-plan.md" in docs
    assert any(
        rel.startswith(".claude/skills/") and rel.endswith("/SKILL.md") for rel in docs
    )
    assert sum(_PINS.values()) > 0


# --- synthetic pin_violations ---------------------------------------------------


def test_new_doc_with_no_refs_and_no_pin_passes() -> None:
    assert pin_violations({}, {}) == []
    assert pin_violations({"x.md": 0}, {}) == []


def test_new_doc_with_a_ref_and_no_pin_fails_at_zero() -> None:
    problems = pin_violations({".claude/commands/new.md": 1}, {})
    assert len(problems) == 1
    assert "pin is 0" in problems[0]
    assert "Never raise a pin" in problems[0]


def test_rising_and_falling_counts_both_fail() -> None:
    rise = pin_violations({"a.md": 3}, {"a.md": 2})
    fall = pin_violations({"a.md": 1}, {"a.md": 2})
    assert "Never raise a pin" in rise[0]
    assert "Lower the pin to 1" in fall[0]


def test_stale_and_nonpositive_pins_fail() -> None:
    assert "stale pin entry" in pin_violations({}, {"gone.md": 4})[0]
    assert "must be positive" in pin_violations({"a.md": 0}, {"a.md": 0})[0]


# --- review rule file and delivery ----------------------------------------------


def _rule_text() -> str:
    return (_REPO_ROOT / _RULE_FILE).read_text(encoding="utf-8")


def test_review_extras_states_the_rule() -> None:
    text = _rule_text()
    lowered = text.lower()
    for phrase in (
        "ticket number",
        "dated operator note",
        "incident narrative",
        ".claude/skills",
        ".claude/commands",
        "changelog.md",
        "docs/adr",
        "commit message",
    ):
        assert phrase in lowered, phrase
    assert len(text.splitlines()) <= 30
    assert count_ticket_refs(text) == 0


def test_every_codex_role_receives_the_real_rubric() -> None:
    text = _rule_text()
    roles = sorted(_REVIEWER_ROLE_AGENT_FILES)
    assert len(roles) == 10
    for role in roles:
        prompt = _build_reviewer_prompt(
            role,
            agent_spec_text="SPEC",
            diff=_make_diff(),
            changed_files=["src/cw/foo.py"],
            plan_text=None,
            ticket_text=None,
            project_rubrics=text,
            repo_policy_section=None,
            sensitive_hits=[],
        )
        assert f"## Project Rubrics\n{text}" in prompt, role


def test_the_rule_file_is_the_path_every_lane_reads() -> None:
    assert REVIEW_EXTRAS_PATH == _RULE_FILE
    assert (_REPO_ROOT / REVIEW_EXTRAS_PATH).is_file()
    for doc in (".claude/commands/review.md", ".claude/commands/auto-dev-review.md"):
        assert _RULE_FILE in (_REPO_ROOT / doc).read_text(encoding="utf-8"), doc
