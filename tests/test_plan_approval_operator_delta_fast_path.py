"""Guard tests for exact plan-approval equality and ``cw body-sha`` (#2433, #2761).

These are pure-markdown assertions over the plan-stage instructions. The
operator-authority-delta alternate this file once covered is gone (#4646): only
a row approval whose fingerprint equals the draft's clears the Large gate.
Shared readers are imported from the established test helpers.
"""

import re

from tests._shared.workflow_text import (
    _appendix,
    _checkpoint1_section,
    _cmd,
    _norm,
)
from tests.test_auto_dev_preflight_resolutions import _after
from tests.test_plan_stage_settlement import (
    DELTA_RESET_ANCHOR,
    FINGERPRINT_READ_ANCHOR,
    _cap_check_block,
    _step1c0_block,
)

# How far either side of a `body_sha` mention the #2761 guard scans for a
# hand-hash description.
_NEARBY_SPAN = 250


def test_checkpoint1_existing_equality_language_still_present() -> None:
    section = _norm(_checkpoint1_section())
    assert "equal to `draft_fp`" in section
    assert (
        "non-null `queue_metadata.plan_approved_at` **AND** non-null "
        "`queue_metadata.plan_approved_fingerprint`"
    ) in section


def test_step1a0b_fast_path_needs_the_exact_fingerprint() -> None:
    window = _norm(_after(_appendix("plan"), "Fingerprint fast-path check", span=1200))
    assert "that fingerprint equal to `draft_fp`" in window
    assert (
        "No comment, and no absence of comments, carries an approval across a mismatch."
    ) in window


def test_checkpoint1_revocation_marker_gates_the_row_path() -> None:
    window = _norm(
        _after(
            _checkpoint1_section(),
            "Before accepting the row path",
            span=900,
        )
    )
    assert "treat the entire row-path evidence pair as revoked and absent" in window
    assert "a later `plan_approved_at` is a fresh approval" in window


def test_fingerprint_mismatch_always_re_parks_a_large_draft() -> None:
    window = _norm(
        _after(
            _checkpoint1_section(),
            "**Fingerprint mismatch sub-case (#2102).**",
            span=1800,
        )
    )
    assert (
        "For a ticket plan or a resumed draft classified **Large** it always "
        "re-parks: EXIT `plan_pending_approval`"
    ) in window
    assert "quote both fingerprints" in window
    assert (
        "A ticket plan or resumed draft classified **Small** follows the ordinary "
        "AUTO-SKIP path"
    ) in window


# ---------------------------------------------------------------------------
# #2761 -- `body_sha` is the output of `cw body-sha`, never a hand-computed
# hash. The definition lives once, in auto-dev-plan.md's Tracker-state-delta
# reset; every other site points at the command instead of describing it.
# ---------------------------------------------------------------------------


def _delta_reset_window() -> str:
    return _norm(_after(_cap_check_block(), DELTA_RESET_ANCHOR, span=2600))


def test_tracker_state_delta_reset_defines_body_sha_via_cw_body_sha() -> None:
    window = _delta_reset_window()
    assert "`cw body-sha <n> -c <client>`" in window
    assert "`cw body-sha --body-file .cw/ticket-body.txt`" in window
    assert "the get-issue operation" in window
    assert "with the Write tool" in window
    assert "`cw.plan_fingerprint.compute_body_sha`" in window
    assert "the same function `cw dev-queue approve` uses" in window
    assert "never hash the body by hand" in window


def test_tracker_state_delta_reset_says_what_to_do_when_cw_body_sha_fails() -> None:
    window = _delta_reset_window()
    assert "if `cw body-sha` exits non-zero, do not persist a `body_sha`" in window
    assert "leave the marker absent" in window
    assert "write no `plan-stage-last-evaluated` line this round" in window
    assert "never substitute a hand-computed hash" in window


def test_appendix_fingerprint_read_obtains_body_sha_from_cw_body_sha() -> None:
    window = _norm(_after(_step1c0_block(), FINGERPRINT_READ_ANCHOR, span=1200))
    assert "obtained from `cw body-sha`" in window
    assert "*Tracker-state-delta reset* in `auto-dev-plan.md`" in window
    assert "SHA-256" not in window


def test_no_prompt_describes_body_sha_as_a_hand_computed_hash() -> None:
    """No `sha256`/`sha256sum` wording sits near any `body_sha` mention in the
    three prompt files, and the old description is gone everywhere."""
    for text in (_cmd("auto-dev-plan.md"), _appendix("plan"), _cmd("auto-dev.md")):
        norm = _norm(text)
        assert "sha256sum" not in norm
        assert "SHA-256 of the live-fetched" not in norm
        assert "computed over the raw string" not in norm
        for match in re.finditer("body_sha", norm):
            nearby = norm[
                max(0, match.start() - _NEARBY_SPAN) : match.end() + _NEARBY_SPAN
            ].lower()
            assert "sha256" not in nearby
            assert "sha-256 of" not in nearby
