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
_ISOLATION_HEAD = "## Your Isolation Worktree"
_FENCE_END = "\n  ```"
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


def _isolation_block() -> str:
    """The verbatim block only an isolation reviewer's prompt carries (#4389)."""
    section = _section_between(
        _cmd("auto-dev-review.md"), _PROMPT_START, _OUTPUT_CONTRACT
    )
    assert _ISOLATION_HEAD in section
    return _norm(_section_between(section, _ISOLATION_HEAD, _FENCE_END))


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


def test_isolation_block_precedes_the_unrun_block_and_does_not_name_its_heading() -> (
    None
):
    section = _section_between(
        _cmd("auto-dev-review.md"), _PROMPT_START, _OUTPUT_CONTRACT
    )
    assert section.index(_ISOLATION_HEAD) < section.index(_BLOCK_HEAD)
    assert _BLOCK_HEAD not in _isolation_block()


def test_isolation_block_runs_setup_only_in_the_reviewers_own_tree() -> None:
    block = _isolation_block()
    assert "`cw worktree setup -c <client>` once, from that worktree" in block
    assert "it applies only to your own isolation worktree" in block
    assert "Never run it, or any other install, anywhere else." in block


def test_isolation_block_decides_by_exit_status_alone() -> None:
    assert (
        "Decide by the call's exit status alone, never by your reading of the cause"
        in _isolation_block()
    )


def test_failed_setup_is_an_ok_coverage_note_and_runs_no_tests() -> None:
    bullet = _section_between(
        _isolation_block(), "- Any other exit status:", "- No exit status"
    )
    assert "run no test or gate in this tree" in bullet
    assert "`read-only: worktree setup failed (exit <status>);`" in bullet
    assert 'keep `status: "ok"` unless another `degraded` cause' in bullet
    assert "`## Project-Specific Rubrics` requires you to execute" in bullet
    assert 'report `status: "degraded"`' in bullet


def test_setup_without_an_exit_status_is_degraded_unless_recorded_failed() -> None:
    block = _isolation_block()
    bullet = block[block.index("- No exit status") :]
    assert "run no test or gate in this tree" in bullet
    assert "Do not wait for or poll the call" in bullet
    assert "`cw worktree setup -c <client> --status`" in bullet
    assert 'Only `"state": "failed"` counts as a setup failure' in bullet
    assert 'Anything else is `status: "degraded"`' in bullet


def test_failed_test_after_ready_setup_is_never_a_read_only_note() -> None:
    bullet = _section_between(
        _isolation_block(),
        '- Exit 0 with `"state": "ready"`',
        '- Exit 0 with `"state": "not_configured"`',
    )
    assert 'is a finding or `status: "degraded"`' in bullet
    assert "whatever you believe the cause is" in bullet
    assert "It is never a `read-only:` note." in bullet


def test_isolated_roles_are_told_to_prepare_their_tree() -> None:
    access = _section_between(
        _cmd("auto-dev-review.md"),
        "**Transitive Impact and tree access",
        _PROMPT_START,
    )
    assert "then prepare that tree as the `## Your Isolation Worktree` block" in access


def test_failed_setup_is_rendered_in_friction_and_the_disposition_summary() -> None:
    content = _norm(_cmd("auto-dev-review.md"))
    assert "`reviewer_setup_failed: <role> (exit <status>)`" in content
    assert (
        "`Coverage: <role> ran no tests, worktree setup failed (exit <status>)`"
        in content
    )


def test_shared_worktree_still_forbids_installs() -> None:
    shared = _section_between(
        _cmd("auto-dev-review.md"), "## Shared Worktree", _FENCE_END
    )
    assert "no dependency installs" in shared


def test_a_failed_run_is_never_excused_as_environmental() -> None:
    assert "ran and failed only because of your environment" not in _norm(
        _cmd("auto-dev-review.md")
    )
