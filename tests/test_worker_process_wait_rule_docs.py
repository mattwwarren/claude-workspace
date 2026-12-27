"""Doc-structure guards for #3029: dispatched workers must never wait in a
``while``/``until`` loop on ``pgrep`` or ``pidof``.

Both match every process on the host, so a sibling worktree's identical test
run keeps the loop alive, and ``pgrep -f`` also matches the loop's own shell.
The rule is carried on three Claude-facing surfaces (the Worker Execution
Discipline section of ``auto-dev.md``, the impl prompt list and the review
fix-loop prompt); the opencode/codex preamble and the codex fix prompt carry it
as code (see ``tests/test_opencode_runner.py`` and
``tests/test_codex_fix_loop_commit.py``). It is advice: cw refuses no command
(#4596). The markdown is hard-wrapped, so every assertion runs on
``_norm``-collapsed text.
"""

from __future__ import annotations

from tests._shared.workflow_text import (
    _COMMANDS_ROOT,
    _cmd,
    _norm,
    _section_between,
)
from tests.test_worker_git_stash_rule_docs import assert_no_retired_guard

_ONE_OFF = "A one-off `pgrep` or `pidof` outside a loop is fine"


def test_auto_dev_discipline_rule_5_follows_rule_4_and_carries_the_recipe() -> None:
    section = _norm(
        _section_between(
            _cmd("auto-dev.md"),
            "## Worker Execution Discipline",
            "## Comment provenance rule",
        )
    )

    rule_4 = section.index("4. Never run a bare `git stash`")
    rule_5 = section.index("5. Never wait in a `while` or `until` loop")
    assert rule_4 < rule_5

    rule = section[rule_5:]
    for literal in (
        "`pgrep` or `pidof`",
        "match every process on the host",
        "`pgrep -f` also matches the loop's own shell",
        "Run a quality gate or a `git push` as a gate job (rule 8)",
        "any other command in the foreground",
        "its own pid or exit-code file",
        _ONE_OFF,
        "(#3029)",
    ):
        assert literal in rule, literal
    assert_no_retired_guard(rule)
    assert "`timeout <N>`" not in rule[: rule.index(_ONE_OFF)]


def test_impl_prompt_list_carries_the_process_wait_bullet() -> None:
    content = _norm(_cmd("auto-dev-impl.md"))

    stash = content.index("- Instruction never to run a bare `git stash`")
    bullet = content.index(
        "- Instruction never to wait in a `while` or `until` loop on `pgrep`"
    )
    next_bullet = content.index("- **Pre-mutation guard (hard, not prose)")
    assert stash < bullet < next_bullet
    window = content[bullet:next_bullet]
    assert "run a quality gate or a `git push` as a gate job" in window
    assert "`timeout <N>`" not in window
    assert "its own pid or exit-code file" in window
    assert _ONE_OFF in window


def test_review_fix_loop_prompt_carries_the_process_wait_instruction() -> None:
    content = _norm(_cmd("auto-dev-review.md"))

    stash = content.index("Never run a bare `git stash`")
    anchor = content.index(
        "Never wait in a `while` or `until` loop on `pgrep` or `pidof`"
    )
    end = content.index("3b. **Orchestrator fix gate**")
    assert stash < anchor < end
    window = content[anchor:end]
    assert "Run a quality gate or a `git push` as a gate job" in window
    assert "`timeout <N>`" not in window
    assert "its own pid or exit-code file" in window
    assert _ONE_OFF in window


def test_no_command_doc_names_a_retired_guard() -> None:
    """The stage docs must not send a worker to a check that no longer runs."""
    for path in sorted(_COMMANDS_ROOT.glob("*.md")):
        assert_no_retired_guard(path.read_text(encoding="utf-8"))
