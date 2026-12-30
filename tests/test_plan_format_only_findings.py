"""Guard tests: Plan Reviewer format-only severity floor + defense-in-depth (#1393).

Pure-markdown assertions over the auto-dev pipeline instruction files. Mirrors the
``read_text()`` + literal-substring/window convention of
``test_auto_dev_preflight_resolutions.py`` / ``test_auto_dev_model_pins.py``.
``_cmd`` is imported from ``tests.conftest`` (#1787); ``_agent`` remains a
local duplicate (no shared module for it); ``_after`` is imported from
``test_auto_dev_preflight_resolutions`` rather than duplicated, since that file
already defines it.

Background: a Plan Reviewer finding that is purely a format/shape regression of an
already-content-verified section was unconditionally MUST_FIX, even when the
underlying facts were still accurate. The fix added (1) a format-only severity
floor to Plan Reviewer's Check 1 Reject/MUST_FIX criteria, and (2) a one-shot
Format-Only revision cycle in auto-dev-plan.md's Step 1f.3/1f.4. RFC 0024 P8
retired (2): a dispatched headless row now gates on the findings ledger, whose
rule bar downgrades an unruled MUST_FIX and allows three revisions.
"""

from pathlib import Path

from tests._shared.workflow_text import _cmd
from tests.test_auto_dev_preflight_resolutions import _after

ROOT = Path(__file__).parent.parent
AGENTS = ROOT / ".claude" / "agents"

CARVEOUT_ANCHOR = "**Format-only carve-out (severity floor).**"
FORMAT_ONLY_REVISION_ANCHOR = "**Format-only revision (defense-in-depth).**"


def _agent(name: str) -> str:
    return (AGENTS / name).read_text()


def test_reviewer_documents_severity_floor() -> None:
    """A verified format/shape regression is SHOULD_FIX, not MUST_FIX."""
    content = _agent("plan-reviewer.md")
    window = _after(content, CARVEOUT_ANCHOR, span=1200)
    assert "not automatically MUST_FIX" in window
    assert "Downgrade to SHOULD_FIX" in window


def test_reviewer_severity_floor_requires_independent_reverification() -> None:
    """The carve-out requires re-reading/confirming claims in *this* pass."""
    content = _agent("plan-reviewer.md")
    window = _after(content, CARVEOUT_ANCHOR, span=1200)
    assert (
        "the reviewer independently re-reads the cited touch-points in "
        "*this* review pass and confirms every claim is still accurate" in window
    )
    assert (
        "reusing a prior pass's verdict without re-reading does not qualify" in window
    )


def test_reviewer_severity_floor_excludes_unverifiable_regressions() -> None:
    """The carve-out does not apply when the regression destroys verifiability."""
    content = _agent("plan-reviewer.md")
    window = _after(content, CARVEOUT_ANCHOR, span=1200)
    assert (
        "does **not** apply when the regression also destroys verifiability" in window
    )
    assert "those cases remain MUST_FIX per the Reject bullets above" in window


def test_reviewer_reserves_format_only_category() -> None:
    """The `<category>` finding-line slot reserves the literal value `Format-Only`."""
    content = _agent("plan-reviewer.md")
    assert "**Reserved category:** `Format-Only`" in content


def test_reviewer_carveout_scoped_to_required_sections_only() -> None:
    """The carve-out is scoped to Check 1's 3 required sections, not Checks 2-5."""
    content = _agent("plan-reviewer.md")
    window = _after(content, CARVEOUT_ANCHOR, span=1200)
    assert "## Patterns Found" in window
    assert "## Touch-point Contract" in window
    assert "## Pre-flight Resolution Conformance" in window
    assert "does not extend to Checks 2-5" in window


def test_plan_step1f4_sonnet_pin_preserved() -> None:
    """Regression guard: the sonnet pin substring test_auto_dev_model_pins.py checks."""
    content = _cmd("auto-dev-plan.md")
    assert (
        'Re-spawn the **Plan** agent (`subagent_type: "Plan", model: "sonnet"`)'
        in content
    )


def test_plan_interactive_must_fix_branches_unchanged() -> None:
    """Regression guard: the interactive MUST_FIX gating bullets are kept verbatim.

    A dispatched headless row gates on the ``cw dev-queue plan-ledger record``
    verdict (RFC 0024 P8), so the Format-Only one-shot cycle and the headless
    persists-after-1-cycle bullet are gone; the interactive fallback stays.
    """
    content = _cmd("auto-dev-plan.md")
    assert (
        "**MUST_FIX, 1st cycle, Small or interactive** → spawn plan-revision "
        "agent (Step 1f.4), re-review once."
    ) in content
    assert (
        "**MUST_FIX persists after 1 revision cycle, interactive** → "
        "AskUserQuestion: post stale plan to the ticket anyway / abandon ticket."
    ) in content
    assert "format-only cycle" not in content
    assert FORMAT_ONLY_REVISION_ANCHOR not in content


def test_plan_spec_marker_stays_v2() -> None:
    """The plan-spec marker stays v2 — no version bump for this ticket."""
    content = _cmd("auto-dev-plan.md")
    assert "plan-spec" in content
    assert "v2" in content
    assert "v3" not in content
