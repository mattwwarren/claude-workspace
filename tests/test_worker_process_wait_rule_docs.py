"""Doc-structure guards for #3029: dispatched workers must never wait in a
``while``/``until`` loop on ``pgrep`` or ``pidof``.

Both match every process on the host, so a sibling worktree's identical test
run keeps the loop alive, and ``pgrep -f`` also matches the loop's own shell.
The rule is carried on three Claude-facing surfaces (the Worker Execution
Discipline section of ``auto-dev.md``, the impl prompt list and the review
fix-loop prompt); the opencode/codex preamble and the codex fix prompt carry it
as code (see ``tests/test_opencode_runner.py`` and
``tests/test_codex_fix_loop_commit.py``). ``cw guard-busy-wait`` enforces it on
Claude-hosted Bash calls, so a skill's own ``bash`` fence must never trip the
matcher: that lint lives here too. The markdown is hard-wrapped, so every
assertion runs on ``_norm``-collapsed text.
"""

from __future__ import annotations

from pathlib import Path

from cw.cli.guard_busy_wait import _waits_on_process_scan
from tests._shared.workflow_text import (
    _REPO_ROOT,
    _bash_fences,
    _cmd,
    _norm,
    _section_between,
)

_ONE_OFF = "A one-off `pgrep` or `pidof` outside a loop is fine"
_INCIDENT = (
    'until ! pgrep -f "pytest tests/ -m not integration" >/dev/null; '
    "do sleep 5; done; echo done"
)
_PROSE_ROOTS = ("commands", "skills", "agents")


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
        "`cw guard-busy-wait`",
        "(#3029)",
    ):
        assert literal in rule, literal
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


def _prose_files() -> list[Path]:
    claude = _REPO_ROOT / ".claude"
    return sorted(
        path for root in _PROSE_ROOTS for path in (claude / root).rglob("*.md")
    )


def test_no_skill_or_command_bash_fence_waits_on_a_process_scan() -> None:
    """A dispatched worker copying a prose ``bash`` fence verbatim must not be
    refused by the hook that guards it."""
    offenders: list[str] = []
    fences_seen = 0
    for path in _prose_files():
        for fence in _bash_fences(path.read_text(encoding="utf-8")):
            fences_seen += 1
            if _waits_on_process_scan(fence):
                offenders.append(str(path.relative_to(_REPO_ROOT)))
    assert fences_seen > 0
    assert offenders == []


def test_fence_lint_positive_control() -> None:
    """The lint cannot pass vacuously: a synthetic fence carrying the incident
    command trips the matcher, with and without a leading comment line."""
    plain = f"intro\n\n```bash\n{_INCIDENT}\n```\n"
    commented = f"intro\n\n```bash\necho start # note\n{_INCIDENT}\n```\n"

    for markdown in (plain, commented):
        fences = _bash_fences(markdown)
        assert len(fences) == 1
        assert _waits_on_process_scan(fences[0])
