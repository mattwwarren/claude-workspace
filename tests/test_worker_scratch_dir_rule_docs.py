"""Doc-structure guards for #4059: a headless worker must never improvise a Bash
command that can stop on a permission prompt.

Nobody answers a prompt in a headless session, so the command hangs until the
orchestrator closes the session and the lane slot stays held. Two improvised
shapes caused it: a worker's own scratch setup (``mkdir -p`` plus ``rm -f`` over
a glob) and an extra check piped through ``jq`` with a filter. The rule is
carried on four Claude-facing surfaces: Worker Execution Discipline rule 6 in
``auto-dev.md``, the impl prompt list, the review fix-loop prompt, and the
review orchestrator's orientation in ``auto-dev-review.md``. The opencode and
codex preambles are out of scope: they carry the stash and process-wait rules
as code, and no evidence shows they share this failure. The markdown is
hard-wrapped, so every assertion runs on ``_norm``-collapsed text.
"""

from __future__ import annotations

from tests._shared.workflow_text import _cmd, _norm, _section_between
from tests.test_worker_git_stash_rule_docs import _discipline_section

_RULE_LITERALS = (
    ".cw/tmp/",
    "Write tool",
    "mkdir",
    "over a variable or a glob",
    "`jq` with a filter",
)
_PRESCRIBED = "A command a stage doc prescribes"
_RULE_6_END = "`auto-dev-review.md`'s Step 3a dispatch-shape section carries a sibling"


def test_auto_dev_discipline_rule_6_follows_rule_5() -> None:
    section = _discipline_section()

    rule_5 = section.index("5. Never wait in a `while` or `until` loop")
    rule_6 = section.index(
        "6. Never improvise a Bash command that can stop on a permission prompt"
    )
    sibling = section.index(_RULE_6_END)
    assert rule_5 < rule_6 < sibling


def test_rule_6_carries_the_scratch_recipe() -> None:
    section = _discipline_section()
    start = section.index("6. Never improvise a Bash command")
    rule = section[start : section.index(_RULE_6_END)]
    for literal in (
        "nobody to answer",
        "lane slot stays held",
        ".cw/tmp/",
        "fresh, uniquely named path",
        "the stage's `attempt` number from `.claude/cw-context.json`",
        "not already a directory under `.cw/tmp/`",
        "with the Write tool",
        "(no `mkdir`)",
        (
            "Never reset a directory with `rm`, `rm -f` or `rm -rf` over a variable "
            "or a glob"
        ),
        "pick a new name instead",
        "git-excluded",
        "`jq` with a filter",
        "one simple command per Bash call",
        "Read the command's own output",
        "do not retry another spelling",
    ):
        assert literal in rule, literal


def test_rule_6_governs_only_improvised_commands() -> None:
    section = _discipline_section()
    start = section.index("6. Never improvise a Bash command")
    rule = section[start : section.index(_RULE_6_END)]
    assert _PRESCRIBED in rule
    assert "runs as written" in rule
    assert 'mkdir -p "$TMPDIR"' in rule


def test_impl_prompt_list_carries_the_scratch_bullet() -> None:
    content = _norm(_cmd("auto-dev-impl.md"))

    process_wait = content.index(
        "- Instruction never to wait in a `while` or `until` loop on `pgrep`"
    )
    bullet = content.index(
        "- Instruction never to improvise a Bash command that can stop on a "
        "permission prompt"
    )
    next_bullet = content.index("- **Pre-mutation guard (hard, not prose)")
    assert process_wait < bullet < next_bullet
    window = content[bullet:next_bullet]
    for literal in _RULE_LITERALS:
        assert literal in window, literal
    assert "one simple command per Bash call" in window
    assert "destructive command over a variable or a glob" in window
    assert "own output instead of reshaping it" in window
    assert "run as written" in window


def test_review_fix_loop_prompt_carries_the_scratch_instruction() -> None:
    content = _norm(_cmd("auto-dev-review.md"))

    process_wait = content.index(
        "Never wait in a `while` or `until` loop on `pgrep` or `pidof`"
    )
    anchor = content.index(
        "Never improvise a Bash command that can stop on a permission prompt"
    )
    end = content.index("3b. **Orchestrator fix gate**")
    assert process_wait < anchor < end
    window = content[anchor:end]
    for literal in _RULE_LITERALS:
        assert literal in window, literal
    assert "one simple command per bash call" in window.lower()
    assert "own output instead of reshaping it" in window
    assert "run as written" in window


def test_review_orchestrator_orientation_points_at_rule_6() -> None:
    content = _norm(_cmd("auto-dev-review.md"))

    orientation = content.index("**Orientation:**")
    pointer = content.index("**Unattended Bash.**")
    headless = content.index(
        "In standalone headless invocation: emit `AUTO_DEV_RESULT`"
    )
    assert orientation < pointer < headless

    window = content[pointer:headless]
    for literal in (
        "Worker Execution Discipline rule 6",
        ".cw/tmp/",
        "never `rm` over a variable or a glob",
        "`jq` with a filter",
        "run as written",
    ):
        assert literal in window, literal


def test_section_end_anchor_exists() -> None:
    """Guards the window bound itself: a rename of the Step 3a sibling paragraph
    would otherwise make every rule-6 window run to the end of the file."""
    section = _norm(
        _section_between(
            _cmd("auto-dev.md"),
            "## Worker Execution Discipline",
            "## Comment provenance rule",
        )
    )
    assert _RULE_6_END in section
