"""Guard: the Unreleased changelog section holds each ``### `` subsection once (#4123).

A ``union`` merge driver can leave a repeated ``### Fixed`` or ``### Changed``
under the Unreleased section. ``repair_changelog_conflict`` then refuses every
conflicting PR as ``changelog_ambiguous``. This standalone pytest guard fails
that state under the normal gate. It needs no new hook, and it does not touch
the freeze script (``.claude/scripts/check_changelog_frozen.py``).

Only the first Unreleased section is scanned. Released version sections are
frozen history, and some of them legitimately repeat a subsection.

The real-file test reads ``CHANGELOG_PATH`` directly and not through
``changelog_text()``. It is a repo-state invariant, not an entry pin: the
release-cut simulation in ``test_changelog_text.py`` pools every released
section into Unreleased, which repeats subsections by design, so the invariant
cannot hold in that simulated state.
"""

from __future__ import annotations

import pytest

from tests._shared import workflow_text

pytestmark = pytest.mark.release_cut

_UNRELEASED_NAME = "Unreleased"
_SUBSECTION_PREFIX = "### "
_SECTION_PREFIX = "## "


def _duplicate_unreleased_subsections(text: str) -> dict[str, list[int]]:
    """Map each repeated ``### `` name in the Unreleased section to its 1-based lines.

    The Unreleased section starts at a ``## `` heading naming ``Unreleased`` and
    ends at the next ``## `` heading of any other name.
    """
    seen: dict[str, list[int]] = {}
    in_unreleased = False
    for number, line in enumerate(text.splitlines(), start=1):
        if line.startswith(_SECTION_PREFIX):
            in_unreleased = _UNRELEASED_NAME in line
        elif in_unreleased and line.startswith(_SUBSECTION_PREFIX):
            name = line.removeprefix(_SUBSECTION_PREFIX).strip()
            seen.setdefault(name, []).append(number)
    return {name: nums for name, nums in seen.items() if len(nums) > 1}


def _fixture(*body: str) -> str:
    return "\n".join(
        ["# Changelog", "", "## Unreleased", "", *body, "", "## Earlier releases", ""]
    )


def test_each_unreleased_subsection_once_passes() -> None:
    text = _fixture(
        "### Added",
        "",
        "- a",
        "",
        "### Changed",
        "",
        "- b",
        "",
        "### Fixed",
        "",
        "- c",
        "",
        "### Removed",
        "",
        "- d",
        "",
    )
    assert _duplicate_unreleased_subsections(text) == {}


def test_duplicate_unreleased_subsection_fails() -> None:
    text = _fixture(
        "### Fixed",
        "",
        "- a",
        "",
        "### Added",
        "",
        "- b",
        "",
        "### Fixed",
        "",
        "- c",
        "",
    )
    dupes = _duplicate_unreleased_subsections(text)
    assert list(dupes) == ["Fixed"]
    assert len(dupes["Fixed"]) == 2


def test_each_duplicated_name_reported_once_with_count() -> None:
    text = _fixture(
        "### Added",
        "",
        "- a",
        "",
        "### Changed",
        "",
        "- b",
        "",
        "### Fixed",
        "",
        "- c",
        "",
        "### Removed",
        "",
        "- d",
        "",
        "### Changed",
        "",
        "- e",
        "",
        "### Fixed",
        "",
        "- f",
        "",
        "### Fixed",
        "",
        "- g",
        "",
    )
    dupes = _duplicate_unreleased_subsections(text)
    assert set(dupes) == {"Changed", "Fixed"}
    assert len(dupes["Fixed"]) == 3
    assert len(dupes["Changed"]) == 2


def test_duplicate_in_earlier_release_section_is_not_flagged() -> None:
    text = "\n".join(
        [
            "## Unreleased",
            "",
            "### Fixed",
            "",
            "- a",
            "",
            "## Earlier releases",
            "",
            "### Fixed",
            "",
            "- b",
            "",
            "### Changed",
            "",
            "- c",
            "",
            "### Fixed",
            "",
            "- d",
            "",
        ]
    )
    assert _duplicate_unreleased_subsections(text) == {}


def test_trailing_whitespace_variant_counts_as_duplicate() -> None:
    text = _fixture("### Fixed", "", "- a", "", "### Fixed ", "", "- b", "")
    assert list(_duplicate_unreleased_subsections(text)) == ["Fixed"]


def test_real_changelog_unreleased_has_no_duplicate_subsections() -> None:
    real = workflow_text.CHANGELOG_PATH.read_text(encoding="utf-8")
    dupes = _duplicate_unreleased_subsections(real)
    assert dupes == {}, f"duplicate ### under Unreleased in CHANGELOG.md: {dupes}"
