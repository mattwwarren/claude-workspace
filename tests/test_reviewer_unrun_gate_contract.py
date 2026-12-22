"""Doc guards for #4071: an unrun test or gate is not a degraded review.

A Claude-lane reviewer that could not run a test, coverage command or gate
because its environment lacks the dependencies used to answer ``degraded``,
which ``cw review workspace finish --status completed`` refuses, so every
round looped. The shared reviewer prompt must now say that running a gate is
optional and that an environment-only inability keeps ``status: "ok"`` with a
``read-only:`` detail, while every other ``degraded`` cause still blocks.

The CLI behaviour (an ``ok`` read-only document finishes, a ``degraded`` one
does not) is pinned in ``tests/test_cli_review_workspace.py``; this file proves
the prose says the same thing and that the fail-closed causes stay named.
"""

from __future__ import annotations

from pathlib import Path

from tests._shared.workflow_text import _cmd, _norm, _section_between

_AGENTS_DIR = Path(__file__).resolve().parents[1] / ".claude" / "agents"
_PROMPT_START = "**Every reviewer prompt must include:**"
_OUTPUT_CONTRACT = "**Output contract.**"
_BLOCK_HEAD = "## Unrun Tests and Gates"
_TEST_REVIEWER_SECTION_START = "### 2. Analyze Coverage"
_TEST_REVIEWER_SECTION_END = "### 3. Review Test Independence"
_LEGACY_COVERAGE_INSTRUCTION = "# Run with coverage report"
_STAGE3_NO_SUCCESS_PIN = (
    "a failed or degraded reviewer must never produce a successful Stage 3 result"
)
_ISOLATION_DEGRADED_PIN = 'report `status: "degraded"`'
_FAIL_CLOSED_CAUSES = (
    "MUST_FIX set does not fit",
    "diff is missing or unreadable",
    "tree access this round gives you is unavailable",
    "## Project-Specific Rubrics",
    "ran and failed because of the changed code is a finding",
    "If you cannot tell whether the environment or the change caused a failure, "
    "report `degraded`.",
)


def _unrun_block() -> str:
    """The verbatim block the reviewer prompt carries, whitespace-normalised."""
    section = _section_between(
        _cmd("auto-dev-review.md"), _PROMPT_START, _OUTPUT_CONTRACT
    )
    assert _BLOCK_HEAD in section, (
        "Unrun Tests and Gates block missing from the reviewer prompt"
    )
    begin = section.index(_BLOCK_HEAD)
    return _norm(section[begin:])


def _test_reviewer_coverage_section() -> str:
    text = (_AGENTS_DIR / "test-reviewer.md").read_text(encoding="utf-8")
    begin = text.index(_TEST_REVIEWER_SECTION_START)
    end = text.index(_TEST_REVIEWER_SECTION_END, begin)
    return _norm(text[begin:end])


def test_unrun_block_sits_in_the_shared_reviewer_prompt() -> None:
    section = _section_between(
        _cmd("auto-dev-review.md"), _PROMPT_START, _OUTPUT_CONTRACT
    )
    assert _BLOCK_HEAD in section


def test_unrun_block_keeps_ok_status_for_environment_only_gap() -> None:
    block = _unrun_block()
    assert 'keep `status: "ok"`' in block
    assert "begin `detail` with `read-only: <what was not run> (<cause>);`" in block


def test_unrun_block_treats_environment_only_failed_run_as_unrun() -> None:
    block = _unrun_block()
    sentence = "A command that ran and failed only because of your environment"
    assert sentence in block
    assert "is one you could not run" in block
    assert "do not file them as findings" in block
    # Part of the `ok` rule, not of the list of `degraded` causes.
    assert block.index(sentence) < block.index("It covers nothing else.")


def test_unrun_block_states_gates_are_optional_not_mandated() -> None:
    block = _unrun_block()
    assert (
        "Running tests, coverage, a linter, a type checker or a build is optional"
        in block
    )


def test_unrun_block_says_health_answers_are_not_lowered() -> None:
    block = _unrun_block()
    assert "EXIT_FOR_HUMAN_REVIEW" in block
    assert "no reason for lower confidence" in block


def test_unrun_block_keeps_every_fail_closed_cause_named() -> None:
    block = _unrun_block()
    for cause in _FAIL_CLOSED_CAUSES:
        assert _norm(cause) in block, cause


def test_unrun_block_is_not_applied_to_dependency_or_isolation_causes_by_role() -> None:
    # The rule is restricted by cause, not by role: no role names are exempted.
    block = _unrun_block()
    assert "Test Reviewer" not in block
    assert "Code Quality Reviewer" not in block


def test_coordinator_appends_reviewer_read_only_friction_line() -> None:
    content = _cmd("auto-dev-review.md")
    assert "reviewer_read_only: <role>" in content
    assert "a `degraded` document still ends the round `failed`" in _norm(content)


def test_test_reviewer_no_longer_mandates_coverage_run() -> None:
    text = (_AGENTS_DIR / "test-reviewer.md").read_text(encoding="utf-8")
    assert _LEGACY_COVERAGE_INSTRUCTION not in text
    section = _test_reviewer_coverage_section()
    assert "optional" in section
    assert "untested critical paths" in section


def test_stage3_no_success_on_failed_or_degraded_still_pinned() -> None:
    assert _STAGE3_NO_SUCCESS_PIN in _norm(_cmd("auto-dev-review.md"))


def test_isolation_fallback_still_requires_degraded() -> None:
    assert _ISOLATION_DEGRADED_PIN in _norm(_cmd("auto-dev-review.md"))
