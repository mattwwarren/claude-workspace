"""Prose contract for the finalize base check on the Claude lane (#3985).

The Pre-Stage Detector Guard reuses an OPEN PR by number. These tests pin the
base check that stops a reused or MERGED PR on another base from being armed or
merged as this row's success, and the ``--expect-base`` arm sites that back it.
"""

from __future__ import annotations

import re

from tests._shared.workflow_text import (
    _COMMANDS_ROOT,
    _REPO_ROOT,
    _SKILLS_ROOT,
    _cmd,
    _section_between,
)

_GUARD_START = "### Pre-Stage Detector Guard"
# ``_cmd`` strips the el markers, so the section ends at the next guard heading.
_GUARD_END = "### Step 4.0: Large-Tier Review Approval Check"
_ARM_CALL = re.compile(r'"\$FINALIZE" arm-automerge [^\n`]*')
# A real arm invocation, not prose such as "`arm-automerge` retries ...": the
# resolved script (``"$FINALIZE"`` or the literal path) followed by the
# subcommand and its arguments, ending at a backtick or line end.
_ARM_INVOCATION = re.compile(
    r'(?:"\$FINALIZE"|prep_pr_finalize\.py) arm-automerge [^\n`]*'
)
_FINALIZE_DOC = ".claude/commands/auto-dev-finalize.md"
# Every arm site that passes ``--expect-base``: the finalize Step 4c self-heal
# arm, the Step 4d arm and the Step 4d interactive retry line.
_EXPECT_BASE_FILES = frozenset({_FINALIZE_DOC})
_EXPECTED_FINALIZE_ARMS = 3
# Arm sites that deliberately do not pass it: ship-it and review-monitor arm a
# PR they just opened or re-armed by number, the cw-session-watch skill and the
# appendix ``recovery_hint`` are orchestrator repair recipes.
_UNFLAGGED_FILES = frozenset(
    {
        ".claude/commands/ship-it.md",
        ".claude/commands/review-monitor.md",
        ".claude/commands/auto-dev-finalize-appendix.md",
        ".claude/skills/cw-session-watch/SKILL.md",
    }
)


def _guard() -> str:
    return _section_between(_cmd("auto-dev-finalize.md"), _GUARD_START, _GUARD_END)


def test_the_guard_reads_the_base_with_the_pr() -> None:
    assert "--json number,state,url,baseRefName" in _guard()


def test_the_guard_parks_a_base_mismatch_without_arming() -> None:
    guard = _guard()
    assert '"external_state_block"' in guard
    assert "`retry_eligible: false`" in guard
    assert "nothing is armed or merged" in guard


def test_the_guard_names_both_bases_in_each_park_text() -> None:
    guard = _guard()
    assert "targets base '<pr_base>' but the row's base is '<base>'" in guard
    assert "merged into '<pr_base>', not the row's base '<base>'" in guard


def test_the_merged_park_does_not_suggest_a_requeue() -> None:
    guard = _guard()
    assert "requeueing finalize cannot clear this" in guard
    assert "Do not suggest a requeue" in guard


def test_the_guard_checks_open_and_merged_and_never_retargets() -> None:
    guard = _guard()
    assert "OPEN or MERGED" in guard
    assert "cw never retargets" in guard
    assert "gh pr edit" not in guard


def test_an_unreadable_base_is_operator_unavailable_and_retryable() -> None:
    guard = _guard()
    assert '"operator_unavailable"' in guard
    assert "`retry_eligible: true`" in guard


def test_every_finalize_arm_passes_expect_base_after_head_sha() -> None:
    arms = _ARM_CALL.findall(_cmd("auto-dev-finalize.md"))
    with_base = [a for a in arms if "--expect-base" in a]
    assert len(arms) == len(with_base) == _EXPECTED_FINALIZE_ARMS, arms
    for arm in with_base:
        assert arm.index("--head-sha") < arm.index("--expect-base")


def _arm_invocations_by_file() -> dict[str, list[str]]:
    docs = [*_COMMANDS_ROOT.rglob("*.md"), *_SKILLS_ROOT.rglob("*.md")]
    found: dict[str, list[str]] = {}
    for path in sorted(docs):
        arms = _ARM_INVOCATION.findall(path.read_text(encoding="utf-8"))
        if arms:
            found[path.relative_to(_REPO_ROOT).as_posix()] = arms
    return found


def test_only_the_allow_listed_files_pass_expect_base_to_arm_automerge() -> None:
    found = _arm_invocations_by_file()
    unlisted = sorted(set(found) - _EXPECT_BASE_FILES - _UNFLAGGED_FILES)
    assert not unlisted, (
        f"unlisted arm-automerge invocation in {unlisted}: add each to "
        "_EXPECT_BASE_FILES (passes --expect-base) or _UNFLAGGED_FILES"
    )
    flagged = {
        name
        for name, arms in found.items()
        if any("--expect-base" in arm for arm in arms)
    }
    assert flagged == _EXPECT_BASE_FILES, flagged
    for name in sorted(_UNFLAGGED_FILES):
        assert name in found, f"{name} has no arm-automerge invocation left"
        assert not any("--expect-base" in arm for arm in found[name]), name


def test_the_base_refusal_is_a_generic_arm_failure_not_retried() -> None:
    finalize = _cmd("auto-dev-finalize.md")
    assert "`pr_base_mismatch:` or `pr_base_unreadable:`" in finalize
    # Both the Step 4c self-heal arm and the Step 4d arm say it.
    assert finalize.count("never retry by re-arming") == 2
    assert (
        "takes this generic branch with the stderr verbatim; "
        "never retry by re-arming, never repair." in finalize
    )
    assert (
        "An exit 1 whose `gh_stderr` begins with `pr_base_mismatch:` or "
        "`pr_base_unreadable:` takes this branch with the stderr verbatim; never "
        "retry by re-arming, never repair: option 1 (Retry) does not apply, and "
        "the headless sentinel takes the appendix's Base-refusal variant for "
        "`recovery_hint` and `retry_eligible`." in finalize
    )


def test_the_appendix_detector_guard_reads_the_base() -> None:
    assert "number,state,url,baseRefName` call" in _cmd("auto-dev-finalize-appendix.md")


def test_the_appendix_sentinel_overrides_the_recovery_hint_for_a_base_refusal() -> None:
    section = _section_between(
        _cmd("auto-dev-finalize-appendix.md"),
        "## Step 4c re-verification failure: the `automerge_not_armed` sentinel",
    )
    start = section.index("**Base-refusal variant.**")
    # The variant sits after the template block and before the (a)-(d) list.
    assert section.index("```\n\n", section.index("```json")) < start
    variant = section[start : section.index("**Variants** —", start)]
    assert "`pr_base_mismatch:` or `pr_base_unreadable:`" in variant
    assert "`blocker.reason` stays `automerge_not_armed`" in variant
    assert "`recovery_hint` and `retry_eligible` override the template's" in variant
    mismatch = next(ln for ln in variant.splitlines() if "`pr_base_mismatch:` →" in ln)
    assert "`retry_eligible: false`" in mismatch
    assert "Retarget the PR to the row's base, then requeue finalize" in mismatch
    assert "do not merge the PR directly" in mismatch
    unreadable = next(
        ln for ln in variant.splitlines() if "`pr_base_unreadable:` →" in ln
    )
    assert "`retry_eligible: true`" in unreadable
    assert "Do not arm or merge the PR by hand" in unreadable
