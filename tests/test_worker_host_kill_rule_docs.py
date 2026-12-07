"""Doc-structure guards for #4062: dispatched workers must never stop a process
by name or pattern (``killall``, ``pkill`` outside ``-P``, ``kill`` fed by
``pgrep``).

Both match processes across the whole host, so a sibling worktree's test run
dies with the worker's. The rule rides the Worker Execution Discipline section
of ``auto-dev.md`` (rule 6, carrying no ticket number, since that file is under
the shipped-doc ticket ratchet), the CLAUDE.md section and the operator
reference. The opencode/codex preamble and the codex fix prompt carry it as
code (see ``tests/test_opencode_runner.py`` and
``tests/test_codex_fix_loop_commit.py``). ``cw guard-host-kill`` enforces it on
Claude-hosted Bash calls, so a skill's own ``bash`` fence must never trip the
matcher: that lint lives here too. The markdown is hard-wrapped, so every
assertion runs on ``_norm``-collapsed text.
"""

from __future__ import annotations

from cw.cli._shell_scan import command_matches
from cw.cli.guard_host_kill import SAFE_FORM, _invokes_host_kill
from tests._shared.workflow_text import (
    _REPO_ROOT,
    _bash_fences,
    _cmd,
    _norm,
    _prose_files,
    _section_between,
)

_INCIDENT = "pkill -f 'pytest tests/ -m not integration'"
_HELP_LINE = (
    "Refuse pkill and killall by name or pattern from a headless worker's Bash call."
)


def _fence_refused(fence: str) -> bool:
    """Whether the guard would refuse *fence*; an unparseable fence is not refused."""
    try:
        return command_matches(fence, _invokes_host_kill)
    except ValueError:
        return False


def test_auto_dev_discipline_rule_6_follows_rule_5_and_carries_the_recipe() -> None:
    section = _norm(
        _section_between(
            _cmd("auto-dev.md"),
            "## Worker Execution Discipline",
            "## Comment provenance rule",
        )
    )

    rule_5 = section.index("5. Never wait in a `while` or `until` loop")
    rule_6 = section.index("6. Never stop a process by name or pattern")
    assert rule_5 < rule_6

    rule = section[rule_6:]
    for literal in (
        "`killall`",
        "`pkill -P <pid>`",
        "`pgrep` or",
        "`pidof`",
        "match processes across the whole host",
        "Record `$!` in a file under `$(git rev-parse --show-toplevel)/.cw/`",
        "`cw guard-host-kill`",
    ):
        assert literal in rule, literal


def test_auto_dev_rule_6_carries_no_ticket_number() -> None:
    """auto-dev.md is under the shipped-doc ticket ratchet: rule 6 adds no ticket."""
    section = _norm(
        _section_between(
            _cmd("auto-dev.md"),
            "6. Never stop a process by name or pattern",
            "`auto-dev-review.md`",
        )
    )
    assert "#4062" not in section


def test_claude_md_section_exists_and_says_prompt_only() -> None:
    content = _norm((_REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8"))

    start = content.index("### Host-wide kills reach other worktrees (#4062)")
    section = content[start : content.index("---", start)]
    assert "prompt-only" in section
    assert "cw guard-host-kill" in section
    assert "#host-wide-kill-guard-4062" in section


def test_config_reference_quotes_the_safe_form_and_help_line() -> None:
    reference = (_REPO_ROOT / "config" / "CONFIG_REFERENCE.md").read_text(
        encoding="utf-8"
    )

    assert SAFE_FORM in reference
    assert _HELP_LINE in reference
    assert "BLOCKED (#4062): " in reference


def test_config_reference_names_the_unguarded_session_kinds() -> None:
    reference = _norm(
        (_REPO_ROOT / "config" / "CONFIG_REFERENCE.md").read_text(encoding="utf-8")
    )

    assert (
        "the review fix agent and the address-review worker run with "
        "`headless=False`, so `guard-host-kill`, `guard-git-stash` and "
        "`guard-hook-install` do not refuse anything they run. For host-wide "
        "kills, the rule in their prompt is their only protection."
    ) in reference


def test_no_skill_or_command_bash_fence_kills_by_name() -> None:
    """A worker copying a prose ``bash`` fence verbatim must not be refused by the
    hook that guards it."""
    offenders: list[str] = []
    fences_seen = 0
    for path in _prose_files():
        for fence in _bash_fences(path.read_text(encoding="utf-8")):
            fences_seen += 1
            if _fence_refused(fence):
                offenders.append(str(path.relative_to(_REPO_ROOT)))
    assert fences_seen > 0
    assert offenders == []


def test_fence_lint_positive_control() -> None:
    """The lint cannot pass vacuously: a synthetic fence carrying the incident
    command is refused, with and without a leading comment line."""
    plain = f"intro\n\n```bash\n{_INCIDENT}\n```\n"
    commented = f"intro\n\n```bash\necho start # note\n{_INCIDENT}\n```\n"

    for markdown in (plain, commented):
        fences = _bash_fences(markdown)
        assert len(fences) == 1
        assert _fence_refused(fences[0])
