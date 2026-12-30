"""Doc pins: Step 4d item 2c, the CI-evidence arm gate (#4539).

Headless claude finalize evaluates the mapped CI checks right before the arm,
waits for the ones GitHub is not proven to require in bounded, event-driven
``gh event listen`` slices, and hands the evaluated SHA to the arm. Assertions
over the finalize command, its appendix, ADR-0014, ``ARCHITECTURE.md`` and the
runbook; the decision itself is ``prep_pr_state.py ci-reuse-plan``.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests._shared.workflow_text import (
    _bash_fences,
    _cmd,
    _norm,
    _section_between,
    changelog_entry,
)
from tests.test_auto_dev_finalize_reuse_path_gates import _paragraph

_ROOT = Path(__file__).parent.parent
_RAW = _cmd("auto-dev-finalize.md", raw=True)
_TAG = "<!-- el: finalize.ci-evidence-arm-gate -->"
_ARM_TAG = "<!-- el: finalize.enable-auto-merge -->"
_BINDING = (
    "Evidence that permits arming auto-merge is bound to the exact SHA passed to"
    " the arm; any head move invalidates it."
)
_ADR = (_ROOT / "docs" / "adr" / "0014-timers-never-destroy-work.md").read_text(
    encoding="utf-8"
)
_ARCHITECTURE = (_ROOT / "ARCHITECTURE.md").read_text(encoding="utf-8")
_RUNBOOK = (_ROOT / "docs" / "dispatch-runbook.md").read_text(encoding="utf-8")
_CONFIG_REFERENCE = (_ROOT / "config" / "CONFIG_REFERENCE.md").read_text(
    encoding="utf-8"
)


def _item() -> str:
    start = _RAW.index(_TAG)
    return _RAW[start : _RAW.index(_ARM_TAG, start)]


def _part(lead: str, end: str) -> str:
    """The normalized part of item 2c from *lead* up to *end*."""
    item = _item()
    start = item.index(lead)
    return _norm(item[start : item.index(end, start + 1)])


def _cannot_arm() -> str:
    return _part("**Can the arm happen?**", "**One evaluation.**")


def _evaluation() -> str:
    return _part("**One evaluation.**", "**The wait.**")


def _wait() -> str:
    return _part("**The wait.**", "**The park after")


def _park() -> str:
    return _part("**The park after", "**Friction.**")


def _arm_item() -> str:
    return _RAW[_RAW.index(_ARM_TAG) :]


def _arm_fence() -> str:
    (fence,) = [
        f
        for f in _bash_fences(_arm_item())
        if '"$FINALIZE" arm-automerge <pr-number>' in f
    ]
    return fence


class TestPlacement:
    def test_sits_after_step_4c5_and_4c6_and_right_before_the_arm(self) -> None:
        assert _RAW.count(_TAG) == 1
        assert (
            _RAW.index("### Step 4c.5")
            < _RAW.index("### Step 4c.6")
            < _RAW.index("**2b. Link the debt tickets")
            < _RAW.index(_TAG)
            < _RAW.index(_ARM_TAG)
        )
        assert "<!-- el" not in _item()[len(_TAG) :]

    def test_is_headless_only_and_runs_even_when_ui_evidence_is_missing(self) -> None:
        text = _norm(_item())
        assert "(headless only)" in text
        assert "Interactive runs skip this item" in text
        assert "runs even when the UI Evidence Gate fired" in text
        assert "skip step 2, run item 2c" in _RAW

    def test_not_in_play_releases_and_arms_without_a_bound_sha(self) -> None:
        text = _part("**In play.**", "**Can the arm happen?**")
        assert "Step 4c saw a live hold" in text
        assert "non-null `park` or a non-empty `skip`" in text
        assert "release any leftover hold" in text
        assert "empty `<EVIDENCE_SHA>`" in text


class TestRestoredHold:
    def _rule(self) -> str:
        return _part("**Restore the hold before any stop.**", "**Can the arm happen?**")

    def test_the_rule_precedes_every_park_and_stop(self) -> None:
        assert "If this run already released the hold" in self._rule()
        assert "every item 2c park or stop below first sets it again" in self._rule()

    def test_the_rule_names_each_stop(self) -> None:
        rule = self._rule()
        for token in (
            "`red` and `hold_error` parks",
            "unusable-plan and missing-marker-gate parks",
            "cannot-arm parks",
            "a gate that fails or is not run",
            "unexpected-seam BLOCK",
            "park after a failure or an expiry",
        ):
            assert token in rule, token

    def test_the_hold_is_set_with_the_gates_and_a_failure_still_parks(self) -> None:
        rule = self._rule()
        assert "ci-hold set --base <base> --gates-json '<gates>'" in rule
        assert "ci_evidence_unavailable: ci-hold set <cause>" in rule
        assert "park or stop anyway, because nothing is armed" in rule


class TestNoArmPossible:
    def test_the_seam_decides_and_a_live_hold_does_not_count_against_it(self) -> None:
        text = _cannot_arm()
        assert "check-automerge-allowed --repo-path <worktree>" in text
        assert "stderr beginning `ci-evidence hold active`" in text
        assert "do not wait" in text

    def test_create_path_parks_deferred(self) -> None:
        assert "Create path: park `awaiting_ci_evidence` flavor `deferred`" in (
            _cannot_arm()
        )

    def test_a_pending_plan_parks_pending_with_or_without_a_leftover_hold(
        self,
    ) -> None:
        text = _cannot_arm()
        bullet = text[text.index("flavor `pending`, with or without") :]
        bullet = bullet[: bullet.index("- Reuse path, `park` null")]
        assert "with or without a leftover hold" in bullet
        assert "park `awaiting_ci_evidence` flavor `pending`" in bullet
        assert "that park's `details`" in bullet
        assert "keep any hold" in bullet
        assert "never ends `shipped`" in bullet

    def test_a_clean_reuse_pass_releases_and_ships_unarmed(self) -> None:
        text = _cannot_arm()
        bullet = text[text.index("- Reuse path, `park` null") :]
        assert "every `run` gate passed" in bullet
        assert "release any leftover hold" in bullet
        assert "with the arm skipped" in bullet
        assert "ends `shipped` without arming" in bullet
        assert "does not park again" in bullet


class TestEvaluation:
    def test_ci_reuse_plan_alone_decides_at_the_captured_sha(self) -> None:
        text = _evaluation()
        assert "EVIDENCE_SHA=$(git rev-parse HEAD)" in text
        assert "--json headRefOid" in text
        assert "ci-reuse-plan --pr <pr_number>" in text
        assert (
            text.index("EVIDENCE_SHA=$(")
            < text.index("--json headRefOid")
            < text.index("ci-reuse-plan --pr")
        )
        assert "It alone decides" in text
        assert "gh pr checks" not in _item()

    def test_every_outcome_has_one_action(self) -> None:
        text = _evaluation()
        for token in (
            "`red` or `hold_error`: emit that park and STOP",
            "`pending`, or the live head differs: take a slice",
            "`deferred` on the create path, `pending` on the reuse path",
            "missing from `skip`: park `deferred`",
            "has not passed at `EVIDENCE_SHA`: run it",
            "Otherwise: release the hold",
        ):
            assert token in text, token

    def test_a_null_park_alone_is_not_green(self) -> None:
        text = _evaluation()
        assert "`park: null` alone is not green" in text
        assert "every mapped gate is green or proven required at that head" in text

    def test_passes_are_kept_per_sha_and_never_recorded(self) -> None:
        text = _evaluation()
        assert "a head move discards them" in text
        assert "no `gate-pass record`" in text


class TestWait:
    def _command(self) -> str:
        (fence,) = _bash_fences(_item())
        return fence.strip()

    def test_the_command_is_exact(self) -> None:
        assert self._command() == (
            "timeout <S+30> gh event listen"
            " --resource https://github.com/<owner>/<repo>/pull/<pr_number>"
            " --event com.github.pull_request.check_suite.status.changed.v1"
            " --timeout <S>s"
        )

    def test_the_three_timeouts_are_ordered(self) -> None:
        text = _wait()
        listener = int(_one(r"`S = min\((\d+), deadline - now\)`", text))
        margin = int(_one(r"timeout <S\+(\d+)>", text))
        tool_ms = int(_one(r"tool `timeout` (\d+)", text))
        assert (listener, margin, tool_ms) == (240, 30, 300000)
        assert listener < listener + margin < tool_ms / 1000

    def test_one_deadline_bounds_the_whole_run(self) -> None:
        text = _wait()
        assert "Capture `date +%s` once" in text
        assert "add 1800" in text
        assert "covers the whole run, re-evaluations and re-arms included" in text
        assert "only while `S > 0`" in text
        assert "in the foreground" in text

    def test_exit_0_and_8_evaluate_again_and_any_other_exit_parks(self) -> None:
        text = _wait()
        assert "Exit `0` (an event) and exit `8` (the slice ended) both lead to" in text
        failure = text[text.index("Any other exit is a listener failure") :]
        for token in ("preview is unavailable", "124", "tool cut-off", "denied call"):
            assert token in failure, token
        assert "Evaluate once more, then park" in failure
        assert "never an `agent_block`" in failure

    def test_state_is_read_before_after_and_at_the_end(self) -> None:
        text = _wait()
        assert "At the deadline, evaluate once more, then park" in text
        assert "before the first slice, after every slice and before parking" in text
        assert "Events are not replayed" in text
        assert "commit-status checks may not fire `check_suite` events" in text

    def test_expiry_and_failure_reach_todays_park(self) -> None:
        text = _park()
        assert "`awaiting_ci_evidence`" in text
        assert "`deferred` on the create path and `pending` on the reuse path" in text
        assert "the last `park` this run saw" in text
        assert (
            "ci_evidence_pending: no mapped-check verdict for head <EVIDENCE_SHA>"
            " (live head <sha>)"
        ) in text
        assert "(ci-reuse-plan unusable)" in text

    def test_friction_names_the_wait_and_the_required_gates(self) -> None:
        text = _norm(_item()[_item().index("**Friction.**") :])
        assert "_gate_ci_required: <gate> via <checks>` when it carries" in text
        assert "_gate_ci_covered: <gate> via <checks>" in text
        assert (
            "ci_evidence_wait: <n> slices, <armed|expired|listener exit <code>>" in text
        )


def _one(pattern: str, text: str) -> str:
    match = re.search(pattern, text)
    assert match is not None, pattern
    return match[1]


class TestHeadBinding:
    def test_the_rule_is_codified_verbatim_in_item_2c(self) -> None:
        assert _BINDING in _norm(_item())

    def test_the_limit_after_the_arm_is_stated(self) -> None:
        for text in (_norm(_item()), _norm(_CONFIG_REFERENCE)):
            assert "a later push by someone with write access stays armed" in text

    def test_the_sha_check_precedes_the_arm_in_the_same_fence(self) -> None:
        fence = _arm_fence()
        check = '[ -z "<EVIDENCE_SHA>" ] || [ "$HEAD_SHA" = "<EVIDENCE_SHA>" ]'
        assert (
            fence.index("HEAD_SHA=$(git rev-parse HEAD)")
            < fence.index(check)
            < fence.index('"$FINALIZE" ready')
            < fence.index('"$FINALIZE" arm-automerge')
        )
        line = next(ln for ln in fence.splitlines() if check in ln)
        # Never exit 0/1/2/3: those are arm results.
        assert line.endswith('|| { echo "ci_evidence_head_moved"; exit 4; }')

    def test_a_moved_head_is_not_an_arm_result(self) -> None:
        text = _norm(_arm_item())
        assert "A `ci_evidence_head_moved` line (exit 4) is not an arm result" in text
        after = text[text.index("A `ci_evidence_head_moved` line") :]
        assert after.index("Return to item 2c.") < after.index("Exit **0**")

    def test_both_re_arm_paths_return_to_item_2c_first(self) -> None:
        for lead in (
            "**Merge-freeze refusal.**",
            "**Conflicting-PR refusal.**",
        ):
            moved = _paragraph(_arm_item(), lead)
            moved = moved[moved.index("`moved`: push plainly") :]
            assert (
                "When CI evidence is in play, return to item 2c after the push and"
                " before that re-arm: its evidence was for the old head."
            ) in moved, lead

    def test_no_headless_release_before_item_2c(self) -> None:
        step = _section_between(_RAW, "### Step 4c.6", "### Step 4d:")
        passing = _paragraph(step, "**Passing run.**")
        headless = passing[: passing.index("Interactive, or headless with no")]
        assert "Headless with CI evidence in play" in headless
        assert "make no release here" in headless
        assert "ci-hold release --repo-path" not in headless
        create = _section_between(
            _RAW, "<!-- el: finalize.ci-deferred-create-path -->", "### Step 4c.5"
        )
        assert "ci-hold release" not in create


class TestRecordedException:
    def test_adr_clarification_rests_on_the_operator_ruling(self) -> None:
        text = _norm(
            _section_between(
                _ADR,
                "## Clarification (#4539): the finalize CI-evidence wait's bound",
            )
        )
        assert "operator ruling of 2026-12-23" in text
        assert "did not already permit it" in text
        assert (
            "Expiry of the wait ends only the wait and reaches the same"
            " `awaiting_ci_evidence` park the run takes today; it destroys nothing"
            " and charges no attempt."
        ) in text
        assert _BINDING[1:] in text
        assert "30 minutes" in text
        assert "240 seconds" in text
        assert "authorizes no other timer" in text

    def test_architecture_lists_the_exception(self) -> None:
        text = _norm(_ARCHITECTURE)
        assert (
            "and the finalize CI-evidence wait's bound (ADR-0014"
            " `Clarification (#4539)`, operator ruling)"
        ) in text
        assert "each is evidence-triggered. —" not in text
        assert "each is evidence-triggered except one" in text

    def test_runbook_states_the_lane_slot_cost(self) -> None:
        assert (
            "The wait holds the lane slot for up to 30 minutes and counts against"
            " host and lane admission."
        ) in _norm(_RUNBOOK)

    def test_config_reference_states_the_proof_rules_and_limits(self) -> None:
        text = _norm(_CONFIG_REFERENCE)
        for token in (
            "`current_user_can_bypass` is `never`",
            "`enforcement_level: everyone`",
            'a list that cannot be read counts as "not required"',
            "`skipped` and `neutral` as passing a required check",
            "Codex finalize never waits",
            "are read after the release",
        ):
            assert token in text, token

    def test_changelog_entry(self) -> None:
        entry = changelog_entry("- Headless finalize no longer parks")
        for token in ("#4539", "gh event listen", "30 minutes", "Codex"):
            assert token in entry, token
