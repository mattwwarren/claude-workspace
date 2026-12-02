"""Prose contract for the finalize base check on the Claude lane (#3985).

The Pre-Stage Detector Guard reuses an OPEN PR by number. These tests pin the
base check that stops a reused or MERGED PR on another base from being armed or
merged as this row's success, and the ``--expect-base`` arm sites that back it.
"""

from __future__ import annotations

import re

from tests._shared.workflow_text import _cmd, _section_between

_GUARD_START = "### Pre-Stage Detector Guard"
# ``_cmd`` strips the el markers, so the section ends at the next guard heading.
_GUARD_END = "### Step 4.0: Large-Tier Review Approval Check"
_ARM_CALL = re.compile(r'"\$FINALIZE" arm-automerge [^\n`]*')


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


def test_both_claude_arm_sites_pass_expect_base_after_head_sha() -> None:
    arms = _ARM_CALL.findall(_cmd("auto-dev-finalize.md"))
    with_base = [a for a in arms if "--expect-base" in a]
    assert len(with_base) >= 3, with_base
    for arm in with_base:
        assert arm.index("--head-sha") < arm.index("--expect-base")


def test_the_base_refusal_is_a_generic_arm_failure_not_retried() -> None:
    finalize = _cmd("auto-dev-finalize.md")
    assert "`pr_base_mismatch:` or `pr_base_unreadable:`" in finalize
    assert "never retry by re-arming" in finalize


def test_the_appendix_detector_guard_reads_the_base() -> None:
    assert "number,state,url,baseRefName` call" in _cmd("auto-dev-finalize-appendix.md")


def test_the_appendix_sentinel_overrides_the_recovery_hint_for_a_base_refusal() -> None:
    section = _section_between(
        _cmd("auto-dev-finalize-appendix.md"),
        "## Step 4c re-verification failure: the `automerge_not_armed` sentinel",
    )
    start = section.index("**Base-refusal variant (#3985).**")
    # The variant sits after the template block and before the (a)-(d) list.
    assert section.index("```\n\n", section.index("```json")) < start
    variant = section[start : section.index("**Variants** —", start)]
    assert "`pr_base_mismatch:` or `pr_base_unreadable:`" in variant
    assert "`blocker.reason` stays `automerge_not_armed`" in variant
    assert "overrides the template's `recovery_hint` and `retry_eligible`" in variant
    mismatch = next(ln for ln in variant.splitlines() if "`pr_base_mismatch:` →" in ln)
    assert "`retry_eligible: false`" in mismatch
    assert "Retarget the PR to the row's base, then requeue finalize" in mismatch
    assert "do not merge the PR directly" in mismatch
    unreadable = next(
        ln for ln in variant.splitlines() if "`pr_base_unreadable:` →" in ln
    )
    assert "`retry_eligible: true`" in unreadable
    assert "Do not arm or merge the PR by hand" in unreadable
