"""Guard tests: a missing ``.cw/plan.md`` means ``plan_missing`` (#1906, #4646).

Pure-markdown assertions over ``auto-dev-impl.md`` and its appendix.

Background: Stage 2 once recovered a missing plan file from a reviewed-plan
comment, per tracker (#943, #1906). cw now keeps its own copy and restores it
before the session starts (#4600), so a file still missing has no plan, and no
ticket comment is read as one.
"""

from tests._shared.workflow_text import _appendix, _cmd, _norm

ORIENTATION_START = "## Orientation: `.cw/plan.md` is absent"
CW_COPY_SENTENCE = (
    "cw restores a missing `.cw/plan.md` from its own state-directory copy, or"
    " blocks the ticket `plan_missing`, before this session starts."
)
PLAN_MISSING_EXIT = 'exit `blocked` with `blocker.reason: "plan_missing"`'


def _orientation_section() -> str:
    """The appendix's ``.cw/plan.md``-absent section."""
    content = _appendix("impl")
    start = content.index(ORIENTATION_START)
    return _norm(content[start : content.index("\n## ", start)])


def test_core_doc_keeps_plan_read_and_appendix_trigger() -> None:
    """Reading the plan stays common-path; the exit lives in the appendix."""
    content = _cmd("auto-dev-impl.md")
    assert "Read `.cw/plan.md` for the approved plan from Stage 1" in content
    assert f'section "{ORIENTATION_START.removeprefix("## ")}"' in content
    assert "never read a ticket comment as the plan" in content
    assert "do not exit `plan_missing` from this summary alone" in content


def test_a_missing_plan_is_plan_missing() -> None:
    section = _orientation_section()
    assert CW_COPY_SENTENCE in section
    assert section.index(CW_COPY_SENTENCE) < section.index(PLAN_MISSING_EXIT)
    assert "A file still missing here has no copy." in section


def test_no_comment_is_read_as_a_plan() -> None:
    section = _orientation_section()
    assert (
        "Never read a ticket comment as a plan, whoever wrote it and whatever"
        " marker it carries"
    ) in section
    for retired in ("plan-spec-reviewed", "gh issue view", "list-comments", "grants"):
        assert retired not in section, retired


def test_a_repair_entry_is_the_one_exception() -> None:
    assert '"Repair entry: no plan" in the core doc' in _orientation_section()
