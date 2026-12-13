"""Doc pins for delta loop rounds on the claude-native lane (#4113, RFC 0022 R2).

The review stage doc takes the round's ``basis`` in the ``loop_round`` pin
fence, echoes it on ``record-round``, keeps the consolidation diff on the full
``$DIFF_BASE`` range, and routes a delta re-review through ``cw review converge
roster``. The operator docs say a delta round's incomplete fix parks on the
existing oscillation stop.
"""

from __future__ import annotations

from tests._shared.workflow_text import _REPO_ROOT, _bash_fences, _cmd, changelog_entry
from tests.test_auto_dev_preflight_resolutions import _after

_REVIEW = "auto-dev-review.md"
_BASIS_LINE = "cw review converge basis >.cw/review-basis.json"


def _doc(relpath: str) -> str:
    return (_REPO_ROOT / relpath).read_text(encoding="utf-8")


def _line(content: str, anchor: str) -> str:
    """The one line of *content* that contains *anchor*."""
    matches = [line for line in content.splitlines() if anchor in line]
    assert len(matches) == 1, f"{anchor!r} is on {len(matches)} lines, want 1"
    return matches[0]


def _record_round_paragraph() -> str:
    return _line(
        _cmd(_REVIEW), "record the round with `cw review converge record-round`.**"
    )


def _rereview_paragraph() -> str:
    return _line(
        _cmd(_REVIEW), "**Clean mode (#2787): the sparse-feedback skip never fires.**"
    )


def test_the_pin_fence_takes_the_basis_after_the_diff_base() -> None:
    [fence] = _bash_fences(_after(_cmd(_REVIEW), "- `loop_round`:", span=900))
    lines = [line.strip() for line in fence.splitlines()]
    diff_base = next(
        i
        for i, line in enumerate(lines)
        if line.startswith("cw review converge diff-base")
    )
    assigned = next(i for i, line in enumerate(lines) if line.startswith("DIFF_BASE="))
    basis = next(i for i, line in enumerate(lines) if line.startswith(_BASIS_LINE))
    assert basis > diff_base
    assert basis > assigned


def test_record_round_echoes_the_basis() -> None:
    paragraph = _record_round_paragraph()
    for needle in (
        "a built-in loop round adds a valid `basis`",
        "`.cw/review-basis.json` verbatim",
        "`reviewed_sha` its `head`",
        "`loop_backend`",
        "`basis no longer matches` exit is not `agent_block`",
    ):
        assert needle in paragraph, needle


def test_consolidation_stays_on_the_full_diff() -> None:
    content = _cmd(_REVIEW)
    step = _line(content, '3. Run, always passing `--base "$FORK_POINT"`')
    assert "the prompt diff and the consolidation diff differ" in step
    assert "stay on the full `$DIFF_BASE` diff" in step
    assert '"<the full diff text>"' in content


def test_full_rereview_roster_comes_from_the_selection_rules() -> None:
    paragraph = _rereview_paragraph()
    assert (
        'takes its roster from the "Reviewer-set selection (v4)" rules, never from '
        "`converge status`"
    ) in paragraph
    assert "roster read from `converge status`" not in _cmd(_REVIEW)


def test_delta_rereview_runs_the_roster_command() -> None:
    paragraph = _rereview_paragraph()
    for needle in (
        "When the `basis` says delta",
        "or another delta trigger",
        "cw review converge roster .cw/review-basis.json",
        "follow its `instructions`",
        "run a full re-review and omit `basis`",
    ):
        assert needle in paragraph, needle


def test_the_appendix_drops_the_full_roster_claim() -> None:
    assert "with the full roster" not in _cmd("auto-dev-review-appendix.md")


def test_the_headless_contract_names_the_command() -> None:
    assert "cw review converge roster" in _doc("docs/headless-contract.md")


def test_the_runbook_states_the_oscillation_park() -> None:
    runbook = _doc("docs/dispatch-runbook.md")
    for needle in (
        "**Delta rounds and the oscillation stop.**",
        "`stop_not_converging` (`reason: oscillation`)",
        "parks `review_not_converging`",
        "another review round runs",
    ):
        assert needle in runbook, needle
    assert "another full round runs" not in runbook
    assert "which runs a normal full review round" not in runbook


def test_the_changelog_entry_names_the_park() -> None:
    entry = changelog_entry("(#4113, RFC 0022 R2)")
    assert "`stop_not_converging`" in entry
    assert "`review_not_converging`" in entry
