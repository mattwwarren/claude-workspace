"""Guard tests: Stage 2's plan-recovery fallback is tracker-aware (#1906).

Pure-markdown assertions over `.claude/commands/auto-dev-impl.md`'s Orientation
paragraph. Mirrors the ``read_text()`` + literal-substring/window convention of
``test_auto_dev_preflight_resolutions.py`` / ``test_plan_persistence.py``.
``_cmd`` is imported from ``tests.conftest`` (#1787); ``_after``/``_nearby``
are imported from
``test_auto_dev_preflight_resolutions`` rather than duplicated, since that file
already defines and exports them.

Background: the Orientation paragraph's `.cw/plan.md`-absent fallback (#943)
hardcoded a GitHub-only recovery path (`gh api user`, `gh issue view ... --json
comments`) with zero `linear` branch, even though the very next paragraph in
the same file ("Comments are live, not cached", #1794) already branches
correctly by tracker. For a Linear-tracked ticket this meant Stage 2 could
never recover an approved plan already posted to the tracker and would
hard-exit `blocker.reason: "plan_missing"` even though Stage 1 genuinely did
complete (GEN-5485). This adds a `linear` sub-branch to the Orientation
paragraph, additive only -- the GitHub sub-branch is untouched.
"""

from tests._shared.workflow_text import _appendix, _cmd
from tests.test_auto_dev_preflight_resolutions import _after, _nearby

ORIENTATION_START = "## Orientation: tracker-aware plan recovery"

GITHUB_BRANCH = "**GitHub (`github-issues`):**"

CW_COPY_SENTENCE = (
    "cw restores a missing `.cw/plan.md` from its own state-directory copy, or"
    " blocks the ticket `plan_missing`, before this session starts; the tracker"
    " fallback below applies only to rows with no cw copy."
)
PLAN_MISSING_EXIT = 'exit `blocked` with `blocker.reason: "plan_missing"`'
WRITE_INSTRUCTION = "Write the comment verbatim to `.cw/plan.md`"
MARKER = "<!-- plan-spec-reviewed"


def _orientation_section() -> str:
    """The Orientation paragraph's ``.cw/plan.md``-absent recovery fallback.

    #1879 relocated this block to ``auto-dev-impl-appendix.md``: per-stage
    dispatch carries Stage 1's plan file forward in the same worktree, so a
    missing ``.cw/plan.md`` is a rare recovery path, not the common one. The
    core doc keeps the ``.cw/plan.md`` read and the trigger sentence; every
    assertion below follows the content rather than being dropped.
    """
    content = _appendix("impl")
    start = content.index(ORIENTATION_START)
    end = content.index("\n## ", start)
    return content[start:end]


def test_core_doc_keeps_plan_read_and_appendix_trigger() -> None:
    """Reading the plan stays common-path; only the fallback moved."""
    content = _cmd("auto-dev-impl.md")
    assert "Read `.cw/plan.md` for the approved plan from Stage 1" in content
    assert "Orientation: tracker-aware plan recovery" in content
    assert "do not exit `plan_missing` from this summary alone" in content


def test_orientation_puts_cws_own_copy_before_the_tracker_fallback() -> None:
    """#4600: the fallback serves only rows cw holds no plan copy for."""
    section = _orientation_section()
    assert CW_COPY_SENTENCE in section
    assert section.index(CW_COPY_SENTENCE) < section.index(
        "Fall back to the tracker (#943)"
    )


def test_orientation_branches_by_tracker_for_plan_recovery() -> None:
    """A `linear` branch exists for the plan-recovery fallback itself (not
    just for comments), proving a Linear-tracked ticket's recovery path
    exists at all (#1906)."""
    section = _orientation_section()
    assert "**Linear" in section
    assert "the list-comments operation" in section


def test_orientation_takes_the_plan_from_the_helpers_grant() -> None:
    """#4599: the helper decides authorship; the prose makes no identity check."""
    section = _orientation_section()
    assert "lists `approved_plan` in `grants`" in section
    assert "`cw ticket snapshot <ticket> -c <client> --json`" in section
    assert "Read the body from the `.cw/context.json` that run wrote." in section
    assert "gh api user" not in section
    assert "`author_id` is in" not in section


def test_orientation_plan_missing_only_after_all_tracker_branches_exhausted() -> None:
    """The `plan_missing` exit reads as covering both branches, not
    implicitly GitHub-only."""
    section = _orientation_section()
    window = _nearby(section, PLAN_MISSING_EXIT, span=250)
    assert "GitHub or Linear" in window
    assert "active tracker's branch above" in window

    linear_idx = section.index("**Linear")
    exit_idx = section.index(PLAN_MISSING_EXIT)
    assert linear_idx < exit_idx


def test_orientation_preserves_marker_requirement() -> None:
    """The marker substring and the `.cw/plan.md` write instruction each
    still appear exactly once -- no duplicated/drifted write instruction."""
    section = _orientation_section()
    assert section.count(MARKER) == 1
    assert section.count(WRITE_INSTRUCTION) == 1


def test_orientation_linear_branch_precedes_or_follows_github_consistently() -> None:
    """Structural ordering lock: the GitHub sub-branch precedes the Linear
    sub-branch (additive-after-existing-text shape), so a future edit can't
    silently reorder/duplicate them."""
    section = _orientation_section()
    github_idx = section.index(GITHUB_BRANCH)
    linear_idx = section.index("**Linear")
    assert github_idx < linear_idx


def test_orientation_fails_closed_without_a_granting_comment() -> None:
    """No granting comment is "none found", never a sentinel-string match."""
    section = _orientation_section()
    window = _after(section, "**Fail-closed fallback:**", span=600)
    assert "when no entry lists `approved_plan`" in window
    assert "do NOT fall back to trusting any marker-bearing comment" in window
    assert "sentinel-string check" in window
    assert '"no reviewed-plan comment found"' in window
    assert "`identity_unresolved`" in window
    for reason in ("no_operator_ids", "author_id_missing", "login_unresolved"):
        assert f"`{reason}`" in window, reason


def test_orientation_helper_failure_is_not_a_missing_plan() -> None:
    window = _after(
        _orientation_section(), "**A helper failure is not a missing plan:**", span=200
    )
    assert '`blocker.reason: "ticket_helper_failed"`, never `plan_missing`' in window
