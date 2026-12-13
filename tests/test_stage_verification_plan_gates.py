"""Tests for cw.stage_verification.plan_gates: gate set B and its named reasons (#3060
R6)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from cw.auto_dev_result.parse import extract_block
from cw.codex_plan._result import parse_plan_turn, stamp_plan_result
from cw.stage_verification.plan_gates import (
    APPROVAL_NEXT_ACTIONS,
    CODEX_PLAN_ARTIFACT_MISSING,
    CODEX_PLAN_GATE_FAILED,
    FILES_MODIFIED_HEADING_GATE,
    MECHANICAL_FORMAT_GATES,
    SCOPE_TIER_LINE_GATE,
    CommentApproval,
    FormatDefects,
    apply_heading_fixes,
    check_artifact,
    check_large_tier_approval,
    check_plan_files,
    check_scope_tier,
    has_approval_evidence,
    heading_format_fixes,
    mechanical_gate_defects,
    reemit_rejection,
    tier_line_repairable,
)
from tests._shared.session_seeding import _make_ticket_task
from tests._tool_fakes import plan_sentinel

if TYPE_CHECKING:
    from pathlib import Path

    from cw.auto_dev_result import AutoDevResult

_FILES = "## Files Modified\n\n- src/cw/x.py\n"
_SMALL = "## Summary\n\n**Scope tier:** small\n\n" + _FILES
_LARGE = "## Summary\n\n**Scope tier:** large\n\n" + _FILES
_FP = "b" * 64
_OTHER_FP = "c" * 64
_PARKED_FP = "d" * 64
_CONSUMED = (
    f"plan_comment_approval_consumed: comment=c9 parked={_PARKED_FP} current={_FP}"
)


def _result(tmp_path: Path, **overrides: Any) -> AutoDevResult:
    block = extract_block(plan_sentinel(**overrides))
    assert block is not None
    return stamp_plan_result(json.loads(block), ticket_id="T-1", worktree=tmp_path)


class TestArtifact:
    def test_empty_plan_text_is_missing(self) -> None:
        failure = check_artifact("  \n")
        assert failure is not None
        assert failure.reason == CODEX_PLAN_ARTIFACT_MISSING

    def test_non_empty_plan_text_passes(self) -> None:
        assert check_artifact(_SMALL) is None


def test_invalid_sentinel_is_validation_failed(tmp_path: Path) -> None:
    content = json.dumps(
        {"plan_markdown": _SMALL, "sentinel": "garbage", "settlements": []}
    )
    parsed = parse_plan_turn(content, ticket_id="T-1", worktree=tmp_path)
    assert getattr(parsed, "reason", None) == "validation_failed"


class TestFilesModified:
    def test_absent_section_fails(self) -> None:
        failure = check_plan_files("## Summary\n\n**Scope tier:** small\n")
        assert failure is not None
        assert failure.reason == CODEX_PLAN_GATE_FAILED
        assert "files_modified" in failure.details

    def test_empty_section_fails(self) -> None:
        failure = check_plan_files("## Files Modified\n\nNothing yet.\n")
        assert failure is not None
        assert "files_modified" in failure.details

    def test_listed_paths_pass(self) -> None:
        assert check_plan_files(_SMALL) is None


class TestScopeTier:
    def test_zero_tier_lines_fail(self) -> None:
        failure = check_scope_tier(_FILES, "small")
        assert failure is not None
        assert failure.reason == CODEX_PLAN_GATE_FAILED
        assert "found 0" in failure.details

    def test_two_tier_lines_fail(self) -> None:
        failure = check_scope_tier(_SMALL + "\n**Scope tier:** large\n", "small")
        assert failure is not None
        assert "found 2" in failure.details

    def test_a_fenced_tier_line_is_not_counted(self) -> None:
        fenced = _SMALL + "\n```\n**Scope tier:** large\n```\n"
        assert check_scope_tier(fenced, "small") is None

    def test_sentinel_and_plan_mismatch_fails(self) -> None:
        failure = check_scope_tier(_SMALL, "large")
        assert failure is not None
        assert "scope_tier_match" in failure.details

    def test_matching_tier_passes(self) -> None:
        assert check_scope_tier(_LARGE, "large") is None


class TestLargeTierApproval:
    def test_small_is_unchanged(self, tmp_path: Path) -> None:
        result = _result(tmp_path)
        check = check_large_tier_approval(result, _make_ticket_task(), _FP)
        assert check.result is result
        assert check.mismatch is None

    def test_large_without_evidence_parks_for_approval(self, tmp_path: Path) -> None:
        result = _result(tmp_path, tier="large")
        check = check_large_tier_approval(result, _make_ticket_task(), _FP)
        assert check.result.status == "plan_pending_approval"
        assert check.result.next_actions == list(APPROVAL_NEXT_ACTIONS)
        assert check.mismatch is None

    def test_matching_evidence_keeps_stage_complete(self, tmp_path: Path) -> None:
        task = _make_ticket_task(
            plan_approved_at=datetime.now(UTC), plan_approved_fingerprint=_FP
        )
        assert has_approval_evidence(task)
        result = _result(tmp_path, tier="large")
        check = check_large_tier_approval(result, task, _FP)
        assert check.result.status == "stage_complete"

    def test_differing_fingerprint_reparks_quoting_both(self, tmp_path: Path) -> None:
        approved = "c" * 64
        task = _make_ticket_task(
            plan_approved_at=datetime.now(UTC), plan_approved_fingerprint=approved
        )
        result = _result(tmp_path, tier="large")
        check = check_large_tier_approval(result, task, _FP)
        assert check.result.status == "plan_pending_approval"
        assert check.mismatch == (approved, _FP)
        (token,) = check.result.friction_highlights
        assert approved in token
        assert _FP in token

    def _approved(self, fingerprint: str) -> Any:
        return _make_ticket_task(
            plan_approved_at=datetime.now(UTC), plan_approved_fingerprint=fingerprint
        )

    @staticmethod
    def _consumed() -> CommentApproval:
        """A comment approval for a plan other than the one being gated."""
        return CommentApproval("c9", parked=_PARKED_FP, current=_FP)

    def test_a_consumed_comment_with_a_matching_row_fingerprint_stays_complete(
        self, tmp_path: Path
    ) -> None:
        """The row approval still covers this plan; the dead comment is noted."""
        check = check_large_tier_approval(
            _result(tmp_path, tier="large"),
            self._approved(_FP),
            _FP,
            comment=self._consumed(),
        )
        assert check.result.status == "stage_complete"
        assert check.mismatch is None
        assert check.result.friction_highlights == [_CONSUMED]

    def test_a_consumed_comment_with_the_alternate_stays_complete(
        self, tmp_path: Path
    ) -> None:
        check = check_large_tier_approval(
            _result(tmp_path, tier="large"),
            self._approved(_OTHER_FP),
            _FP,
            alternate=True,
            comment=self._consumed(),
        )
        assert check.result.status == "stage_complete"
        assert check.mismatch is None
        assert check.result.friction_highlights == [_CONSUMED]

    def test_a_consumed_comment_over_a_mismatched_row_reparks_with_both_notes(
        self, tmp_path: Path
    ) -> None:
        check = check_large_tier_approval(
            _result(tmp_path, tier="large"),
            self._approved(_OTHER_FP),
            _FP,
            comment=self._consumed(),
        )
        assert check.result.status == "plan_pending_approval"
        assert check.mismatch == (_OTHER_FP, _FP)
        consumed, mismatch = check.result.friction_highlights
        assert consumed == _CONSUMED
        assert mismatch.startswith("plan_approval_fingerprint_mismatch:")

    def test_the_alternate_alone_never_approves_without_row_evidence(
        self, tmp_path: Path
    ) -> None:
        check = check_large_tier_approval(
            _result(tmp_path, tier="large"), _make_ticket_task(), _FP, alternate=True
        )
        assert check.result.status == "plan_pending_approval"
        assert check.mismatch is None

    def test_a_consumed_comment_without_row_evidence_parks_with_the_note(
        self, tmp_path: Path
    ) -> None:
        check = check_large_tier_approval(
            _result(tmp_path, tier="large"),
            _make_ticket_task(),
            _FP,
            comment=self._consumed(),
        )
        assert check.result.status == "plan_pending_approval"
        assert check.mismatch is None
        assert check.result.friction_highlights == [_CONSUMED]

    def test_a_comment_for_this_plan_approves_without_row_evidence(
        self, tmp_path: Path
    ) -> None:
        check = check_large_tier_approval(
            _result(tmp_path, tier="large"),
            _make_ticket_task(),
            _FP,
            comment=CommentApproval("c9", parked=_FP, current=_FP),
        )
        assert check.result.status == "stage_complete"
        assert check.result.friction_highlights == []

    def test_a_comment_never_changes_a_small_plan(self, tmp_path: Path) -> None:
        result = _result(tmp_path)
        check = check_large_tier_approval(
            result, _make_ticket_task(), _FP, comment=self._consumed()
        )
        assert check.result is result

    def test_fingerprint_without_timestamp_is_not_evidence(self) -> None:
        task = _make_ticket_task(plan_approved_fingerprint=_FP)
        assert not has_approval_evidence(task)

    def test_park_status_is_left_alone(self, tmp_path: Path) -> None:
        result = _result(tmp_path, tier="large", status="plan_pending_approval")
        check = check_large_tier_approval(result, _make_ticket_task(), _FP)
        assert check.result is result


def test_every_gate_failure_is_not_retry_eligible(tmp_path: Path) -> None:
    from cw.codex_plan._result import plan_blocked

    for failure in (
        check_artifact(""),
        check_plan_files(""),
        check_scope_tier("", "small"),
    ):
        assert failure is not None
        blocked = plan_blocked(
            ticket_id="T-1",
            worktree=tmp_path,
            reason=failure.reason,
            details=failure.details,
        )
        assert blocked.blocker is not None
        assert blocked.blocker.retry_eligible is False


_NO_TIER = "# Plan\n\n## Files Modified\n\n- src/cw/x.py\n"
_PASSING_DOC = "# Plan\n\n**Scope tier:** small\n\n## Files Modified\n\n- src/cw/x.py\n"
_BASE = (
    "## Non-Goals\n\n- Do not X.\n\n## Files Modified\n\n- src/cw/a.py\n- src/cw/b.py\n"
)
_TIER_ONLY_REJECT = "the re-emit changed the plan's content"


class TestMechanicalGateDefects:
    def test_the_named_list_is_exactly_three_gates(self) -> None:
        assert MECHANICAL_FORMAT_GATES == (
            "scope_tier_line",
            "files_modified_heading",
            "working_plan_heading",
        )

    def test_a_passing_plan_has_no_defects(self) -> None:
        assert mechanical_gate_defects(_PASSING_DOC, "small") is None

    def test_a_missing_tier_line_is_mechanical(self) -> None:
        assert mechanical_gate_defects(_NO_TIER, "small") == FormatDefects(
            gates=(SCOPE_TIER_LINE_GATE,), heading_fixes=(), tier="small"
        )

    def test_agreeing_duplicate_tier_lines_are_mechanical(self) -> None:
        text = _PASSING_DOC + "\n**Scope tier:** small\n"
        defects = mechanical_gate_defects(text, "small")
        assert defects is not None
        assert defects.gates == (SCOPE_TIER_LINE_GATE,)

    @pytest.mark.parametrize(
        "heading",
        [
            "### Files Modified",
            "**Files Modified**",
            "## files modified",
            "# Files Modified:",
        ],
    )
    def test_a_misformatted_files_heading_is_mechanical(self, heading: str) -> None:
        text = _PASSING_DOC.replace("## Files Modified", heading)
        assert mechanical_gate_defects(text, "small") == FormatDefects(
            gates=(FILES_MODIFIED_HEADING_GATE,),
            heading_fixes=((heading, "## Files Modified"),),
            tier=None,
        )

    def test_both_gate_set_b_defects_are_reported_together(self) -> None:
        text = "# Plan\n\n### Files Modified\n\n- src/cw/x.py\n"
        assert mechanical_gate_defects(text, "small") == FormatDefects(
            gates=(SCOPE_TIER_LINE_GATE, FILES_MODIFIED_HEADING_GATE),
            heading_fixes=(("### Files Modified", "## Files Modified"),),
            tier="small",
        )

    @pytest.mark.parametrize(
        ("text", "sentinel"),
        [
            ("", "small"),
            ("# Plan\n\n**Scope tier:** small\n", "small"),
            ("**Scope tier:** small\n\n## Files Modified\n\n", "small"),
            (
                "**Scope tier:** small\n\n## Files Modified\n\n"
                "- Note that nothing else is touched\n",
                "small",
            ),
            (
                "**Scope tier:** small\n\n### Files Modified\n\n"
                "- Note that nothing else is touched\n",
                "small",
            ),
            (
                "**Scope tier:** small\n\n### Files Modified\n\n"
                "**Files Modified**\n\n- src/cw/x.py\n",
                "small",
            ),
            (
                "**Scope tier:** large\n\n## Files Modified\n\n- src/cw/x.py\n",
                "small",
            ),
            (
                "**Scope tier:** small\n**Scope tier:** large\n\n"
                "## Files Modified\n\n- src/cw/x.py\n",
                "small",
            ),
            (
                "**Scope tier**: large\n\n## Files Modified\n\n- src/cw/x.py\n",
                "small",
            ),
            (
                "**Scope tier:** medium\n\n## Files Modified\n\n- src/cw/x.py\n",
                "small",
            ),
            (_NO_TIER, None),
            ("# Plan\n\nSome prose.\n", "small"),
            (
                "**Scope tier:** small\nScope tier: large\n\n"
                "### Files Modified\n\n- src/cw/x.py\n",
                "small",
            ),
        ],
    )
    def test_content_failures_are_not_mechanical(
        self, text: str, sentinel: str | None
    ) -> None:
        assert mechanical_gate_defects(text, sentinel) is None


class TestHeadingFormatFixes:
    def test_an_absent_heading_has_no_fix(self) -> None:
        assert heading_format_fixes("# X\n", ("## Files Modified",)) == ()

    def test_a_present_heading_has_no_fix(self) -> None:
        assert heading_format_fixes("## Files Modified\n", ("## Files Modified",)) == ()

    def test_trailing_words_are_not_a_near_miss(self) -> None:
        text = "## Files Modified (draft)\n"
        assert heading_format_fixes(text, ("## Files Modified",)) == ()

    def test_a_fenced_heading_is_ignored(self) -> None:
        text = "```\n### Files Modified\n```\n"
        assert heading_format_fixes(text, ("## Files Modified",)) == ()

    def test_apply_replaces_the_named_line_only(self) -> None:
        text = "### Files Modified\n\n```\n### Files Modified\n```\n"
        fixes = heading_format_fixes(text, ("## Files Modified",))
        assert apply_heading_fixes(text, fixes) == (
            "## Files Modified\n\n```\n### Files Modified\n```\n"
        )


class TestTierLineRepairable:
    def test_a_missing_line_with_a_sentinel_is_repairable(self) -> None:
        assert tier_line_repairable(_NO_TIER, "small") is True

    def test_no_sentinel_tier_is_not_repairable(self) -> None:
        assert tier_line_repairable(_NO_TIER, None) is False

    def test_a_single_disagreeing_line_is_not_repairable(self) -> None:
        text = "**Scope tier:** large\n\n" + _FILES
        assert tier_line_repairable(text, "small") is False


_FILES_ONLY = "## Files Modified\n\n- src/cw/x.py\n"


class TestTierDisagreement:
    @pytest.mark.parametrize(
        "declaration",
        [
            "**Tier:** large",
            "**Scope:** Large",
            "## Scope tier\n\nlarge",
            "## Tier\n\n**Large**",
            "| Scope tier | large |",
            "| Scope tier |\n|---|\n| large |",
            "Scope tier is large",
            "Scope tier = large",
            "**Scope tier (computed):** large",
            "**Scope tier** — large",
            "**Scope tier estimate:** large",
            "- [ ] Tier: large",
            "__Scope tier:__ _large_",
        ],
    )
    def test_the_other_tier_refuses_the_re_emit(self, declaration: str) -> None:
        text = f"# Plan\n\n{declaration}\n\n{_FILES_ONLY}"
        assert tier_line_repairable(text, "small") is False
        assert mechanical_gate_defects(text, "small") is None

    def test_the_other_direction_is_refused_too(self) -> None:
        text = f"**Tier:** small\n\n{_FILES_ONLY}"
        assert tier_line_repairable(text, "large") is False

    @pytest.mark.parametrize(
        "line",
        [
            "**Scope tier:** small (16 files, ~1295 lines, forbidden_touched=false)",
            "**Scope tier:** small (16 files, large_diff=false)",
        ],
    )
    def test_an_agreeing_line_with_a_parenthetical_is_accepted(self, line: str) -> None:
        text = f"{line}\n{line}\n\n{_FILES_ONLY}"
        assert tier_line_repairable(text, "small") is True

    def test_a_fenced_declaration_is_ignored(self) -> None:
        text = f"```\n**Tier:** large\n```\n\n{_FILES_ONLY}"
        assert tier_line_repairable(text, "small") is True

    @pytest.mark.parametrize(
        "declaration",
        [
            "Scope tier - large",
            "Scope tier large",
            "| Scope tier | large |",
            "Scope tier \N{EM DASH} large",
        ],
    )
    def test_a_colonless_disagreement_refuses_a_heading_re_emit(
        self, declaration: str
    ) -> None:
        text = (
            f"**Scope tier:** small\n{declaration}\n\n"
            "### Files Modified\n\n- src/cw/x.py\n"
        )
        assert mechanical_gate_defects(text, "small") is None

    def test_an_agreeing_parenthetical_keeps_a_heading_re_emit(self) -> None:
        text = (
            "**Scope tier:** small (16 files, large_diff=false)\n\n"
            "### Files Modified\n\n- src/cw/x.py\n"
        )
        defects = mechanical_gate_defects(text, "small")
        assert defects is not None
        assert defects.gates == (FILES_MODIFIED_HEADING_GATE,)


class TestReemitReachability:
    @pytest.mark.parametrize(
        "tailed",
        [
            "**Scope tier**: small, 3 files",
            "> **Scope tier:** small",
            "Scope tier: small - 3 files",
        ],
    )
    def test_a_tailed_line_is_kept_and_the_canonical_line_added(
        self, tailed: str
    ) -> None:
        original = f"{tailed}\n\n{_FILES_ONLY}"
        defects = mechanical_gate_defects(original, "small")
        assert defects is not None
        reply = f"**Scope tier:** small\n\n{original}"
        assert reemit_rejection(original, reply, defects) is None
        assert check_scope_tier(reply, "small") is None

    @pytest.mark.parametrize(
        "tier_lines",
        [
            "**Scope tier:** small - 3 files\n**Scope tier:** small - 4 files",
            "**Scope tier:** small (3 files)\n**Scope tier:** small (4 files)",
            "**Scope tier:** small - 3 files\n**Scope tier:** small (4 files)",
        ],
    )
    def test_no_reachable_reply_is_not_eligible(self, tier_lines: str) -> None:
        text = f"{tier_lines}\n\n{_FILES_ONLY}"
        assert tier_line_repairable(text, "small") is False
        assert mechanical_gate_defects(text, "small") is None

    def test_a_note_also_on_an_uncounted_line_stays_eligible(self) -> None:
        text = (
            "**Scope tier:** small - 3 files\nScope tier: small (4 files)\n"
            f"**Scope tier:** small (4 files)\n\n{_FILES_ONLY}"
        )
        assert tier_line_repairable(text, "small") is True


class TestReemitRejection:
    def test_accepts_the_named_fix(self) -> None:
        original = "# Plan\n\n### Files Modified\n\n- src/cw/x.py\n"
        defects = mechanical_gate_defects(original, "small")
        assert defects is not None
        reemit = (
            "# Plan\n\n## Files Modified\n\n- src/cw/x.py\n\n**Scope tier:** small\n"
        )
        assert reemit_rejection(original, reemit, defects) is None

    def test_accepts_dropping_a_duplicate_tier_line(self) -> None:
        original = "**Scope tier:** small\n**Scope tier:** small\n\n" + _FILES
        defects = mechanical_gate_defects(original, "small")
        assert defects is not None
        reemit = "**Scope tier:** small\n\n" + _FILES
        assert reemit_rejection(original, reemit, defects) is None

    @pytest.mark.parametrize(
        "mutated",
        [
            _BASE.replace("Do not X", "Do not Y"),
            _BASE + "- src/cw/c.py\n",
            _BASE.replace("- src/cw/b.py\n", ""),
            _BASE.replace(
                "- src/cw/a.py\n- src/cw/b.py\n", "- src/cw/b.py\n- src/cw/a.py\n"
            ),
            _BASE.replace("- Do not X.\n", ""),
            "## Files Modified\n\n- src/cw/a.py\n- src/cw/b.py\n\n- Do not X.\n",
            "## Files Modified\n\n- src/cw/a.py\n- src/cw/b.py\n\n"
            "## Non-Goals\n\n- Do not X.\n",
        ],
    )
    def test_rejects_a_content_change(self, mutated: str) -> None:
        defects = FormatDefects(gates=(SCOPE_TIER_LINE_GATE,), tier="small")
        reemit = "**Scope tier:** small\n\n" + mutated
        assert reemit_rejection(_BASE, reemit, defects) == _TIER_ONLY_REJECT

    def test_rejects_a_fenced_line_edit(self) -> None:
        original = _BASE + "```\nx = 1\n```\n"
        defects = FormatDefects(gates=(SCOPE_TIER_LINE_GATE,), tier="small")
        reemit = "**Scope tier:** small\n\n" + _BASE + "```\nx = 2\n```\n"
        assert reemit_rejection(original, reemit, defects) == _TIER_ONLY_REJECT

    def test_rejects_a_new_tier_line_naming_the_other_tier(self) -> None:
        defects = FormatDefects(gates=(SCOPE_TIER_LINE_GATE,), tier="small")
        reemit = "**Scope tier:** small\n\n" + _BASE + "\n**Scope tier:** large\n"
        assert reemit_rejection(_BASE, reemit, defects) == (
            "the re-emit wrote a different scope tier line"
        )

    def test_rejects_a_tier_line_with_an_added_tail(self) -> None:
        defects = FormatDefects(gates=(SCOPE_TIER_LINE_GATE,), tier="small")
        reemit = "**Scope tier:** small because it is small\n\n" + _BASE
        assert reemit_rejection(_BASE, reemit, defects) == _TIER_ONLY_REJECT

    def test_rejects_dropping_a_tier_line_parenthetical(self) -> None:
        note = "(15 files, ~1190 lines, forbidden_touched=false)"
        defects = FormatDefects(gates=(SCOPE_TIER_LINE_GATE,), tier="small")
        original = f"**Scope tier:** small {note}\n\n" + _BASE
        assert reemit_rejection(
            original, "**Scope tier:** small\n\n" + _BASE, defects
        ) == ("the re-emit dropped a scope tier note")

    def test_rejects_editing_a_tier_line_parenthetical(self) -> None:
        note = "(15 files, ~1190 lines, forbidden_touched=false)"
        defects = FormatDefects(gates=(SCOPE_TIER_LINE_GATE,), tier="small")
        original = f"**Scope tier:** small {note}\n\n" + _BASE
        edited = (
            "**Scope tier:** small (15 files, ~1200 lines, forbidden_touched=false)"
        )
        assert reemit_rejection(original, edited + "\n\n" + _BASE, defects) is not None

    def test_accepts_a_parenthetical_carried_to_the_canonical_line(self) -> None:
        note = "(15 files, ~1190 lines, forbidden_touched=false)"
        defects = FormatDefects(gates=(SCOPE_TIER_LINE_GATE,), tier="small")
        original = f"### Scope tier: small {note}\n\n" + _BASE
        reemit = f"**Scope tier:** small {note}\n\n" + _BASE
        assert reemit_rejection(original, reemit, defects) is None

    def test_a_heading_only_reemit_may_not_touch_the_tier_line(self) -> None:
        defects = FormatDefects(
            gates=(FILES_MODIFIED_HEADING_GATE,),
            heading_fixes=(("### Files Modified", "## Files Modified"),),
        )
        original = "**Scope tier:** small\n\n### Files Modified\n\n- src/cw/x.py\n"
        reemit = "**Scope tier:** large\n\n## Files Modified\n\n- src/cw/x.py\n"
        assert reemit_rejection(original, reemit, defects) == _TIER_ONLY_REJECT
