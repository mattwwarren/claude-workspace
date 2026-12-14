"""Tests for cw.plan_ledger._sections: line to hashed plan section (#4245)."""

from __future__ import annotations

import hashlib

import pytest

from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.plan_ledger import PlanSection, section_for

PLAN_FILE = ".cw/plan.md"
PLAN = (
    "# Plan: widget\n"  # 1 (preamble)
    "\n"  # 2
    "## Summary\n"  # 3
    "\n"  # 4
    "Add the widget.\n"  # 5
    "\n"  # 6
    "### Detail\n"  # 7
    "More.\n"  # 8
    "\n"  # 9
    "## Files Modified\n"  # 10
    "\n"  # 11
    "- src/cw/widget.py\n"  # 12
)
SUMMARY_BODY = "## Summary\n\nAdd the widget.\n\n### Detail\nMore."
FILES_BODY = "## Files Modified\n\n- src/cw/widget.py"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _whole(plan: str = PLAN) -> PlanSection:
    return PlanSection(None, compute_plan_draft_fingerprint(plan))


@pytest.mark.parametrize("line", [3, 5, 7, 8, 9])
def test_lines_in_a_section_hash_the_section(line: int) -> None:
    section = section_for(PLAN, file=PLAN_FILE, line=line)
    assert section == PlanSection("## Summary", _sha(SUMMARY_BODY))


@pytest.mark.parametrize("line", [10, 12])
def test_last_section_runs_to_eof(line: int) -> None:
    section = section_for(PLAN, file=PLAN_FILE, line=line)
    assert section == PlanSection("## Files Modified", _sha(FILES_BODY))


@pytest.mark.parametrize(
    ("file", "line"),
    [
        (PLAN_FILE, None),
        ("src/cw/widget.py", 5),
        (PLAN_FILE, 0),
        (PLAN_FILE, 13),
        (PLAN_FILE, 1),
        (PLAN_FILE, 2),
    ],
)
def test_whole_plan_fallbacks(file: str, line: int | None) -> None:
    assert section_for(PLAN, file=file, line=line) == _whole()


@pytest.mark.parametrize("file", [".cw/plan.md", ".cw/plan-draft.md", "./.cw/plan.md"])
def test_plan_file_spellings(file: str) -> None:
    assert section_for(PLAN, file=file, line=5).heading == "## Summary"


def test_a_fenced_heading_does_not_split() -> None:
    plan = "## Summary\n\n```\n## not a heading\n```\n\nText.\n"
    section = section_for(plan, file=PLAN_FILE, line=4)
    assert section == PlanSection("## Summary", _sha(plan.rstrip()))


def test_a_leading_bookkeeping_block_leaves_hashes_unchanged() -> None:
    bookkept = "<!-- plan-stage-scan-round: 2 -->\n" + PLAN
    assert section_for(bookkept, file=PLAN_FILE, line=6) == section_for(
        PLAN, file=PLAN_FILE, line=5
    )
    assert section_for(bookkept, file=PLAN_FILE, line=1).heading is None


def test_editing_another_section_keeps_the_hash() -> None:
    edited = PLAN.replace("- src/cw/widget.py", "- src/cw/gadget.py")
    assert section_for(edited, file=PLAN_FILE, line=5) == section_for(
        PLAN, file=PLAN_FILE, line=5
    )


def test_editing_this_section_changes_the_hash() -> None:
    edited = PLAN.replace("Add the widget.", "Add the gadget.")
    assert (
        section_for(edited, file=PLAN_FILE, line=5).sha256
        != section_for(PLAN, file=PLAN_FILE, line=5).sha256
    )


def test_trailing_blank_lines_do_not_change_the_hash() -> None:
    padded = PLAN + "\n\n\n"
    assert section_for(padded, file=PLAN_FILE, line=12) == section_for(
        PLAN, file=PLAN_FILE, line=12
    )
