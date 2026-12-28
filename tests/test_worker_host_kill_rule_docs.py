"""Doc-structure guards for #4062: dispatched workers must never stop a process
by name or pattern (``killall``, ``pkill`` outside ``-P``, ``kill`` fed by
``pgrep``).

Both match processes across the whole host, so a sibling worktree's test run
dies with the worker's. The rule rides the Worker Execution Discipline section
of ``auto-dev.md`` (rule 9, carrying no ticket number, since that file is under
the shipped-doc ticket ratchet), the CLAUDE.md section and the operator
reference. The opencode/codex preamble and the codex fix prompt carry it as
code (see ``tests/test_opencode_runner.py`` and
``tests/test_codex_fix_loop_commit.py``). It is advice: cw refuses no command
(#4596). The markdown is hard-wrapped, so every assertion runs on
``_norm``-collapsed text.
"""

from __future__ import annotations

from tests._shared.workflow_text import (
    _REPO_ROOT,
    _cmd,
    _norm,
    _section_between,
)
from tests.test_worker_git_stash_rule_docs import assert_no_retired_guard


def test_auto_dev_discipline_rule_9_follows_rule_8_and_carries_the_recipe() -> None:
    section = _norm(
        _section_between(
            _cmd("auto-dev.md"),
            "## Worker Execution Discipline",
            "## Comment provenance rule",
        )
    )

    rule_8 = section.index("8. **Gate jobs.**")
    rule_9 = section.index("9. Never stop a process by name or pattern")
    assert rule_8 < rule_9

    rule = section[rule_9:]
    for literal in (
        "`killall`",
        "`pkill -P <pid>`",
        "`pgrep` or",
        "`pidof`",
        "match processes across the whole host",
        "Record `$!` in a file under `$(git rev-parse --show-toplevel)/.cw/`",
    ):
        assert literal in rule, literal
    assert_no_retired_guard(rule)


def test_auto_dev_rule_9_carries_no_ticket_number() -> None:
    """auto-dev.md is under the shipped-doc ticket ratchet: rule 9 adds no ticket."""
    section = _norm(
        _section_between(
            _cmd("auto-dev.md"),
            "9. Never stop a process by name or pattern",
            "`auto-dev-review.md`",
        )
    )
    assert "#4062" not in section


def test_claude_md_section_gives_the_advice_without_enforcement() -> None:
    content = _norm((_REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8"))

    start = content.index("### Host-wide kills reach other worktrees (#4062)")
    section = content[start : content.index("---", start)]
    assert "`pkill -P <pid>`" in section
    assert "cw does not refuse these commands" in section
    assert "CONFIG_REFERENCE.md#host-wide-kills-4062" in section
    assert_no_retired_guard(section)


def test_config_reference_keeps_the_host_kill_advice() -> None:
    reference = (_REPO_ROOT / "config" / "CONFIG_REFERENCE.md").read_text(
        encoding="utf-8"
    )
    section = _norm(
        _section_between(
            reference, "### Host-wide kills (#4062)", "## Orchestrator Configuration"
        )
    )

    assert "`killall`" in section
    assert "`pkill -P <pid>`" in section
    assert "echo $! >" in section
    assert_no_retired_guard(section)
