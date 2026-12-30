"""Doc conformance for "Upgrading" in ``docs/INSTALL.md`` (#4564).

Pins the refusal guidance and the files a manifest-less v1.0.0 install leaves
behind, plus the repo facts that text relies on, so it cannot go stale silently.
Needles are matched after :func:`_norm`, so line wrapping does not matter.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from cw.skills_bundle import is_project_scoped
from tests._shared.workflow_text import _norm

_ROOT = Path(__file__).resolve().parent.parent
_INSTALL = _ROOT / "docs" / "INSTALL.md"
_COMMANDS = _ROOT / ".claude" / "commands"
_REMOVED = ("pull-and-execute.md", "queue-debt.md", "queue-plan.md")
_SCOPED = "ship-it.md"


def _upgrading_section() -> str:
    text = _INSTALL.read_text(encoding="utf-8")
    start = text.index("### Upgrading")
    return _norm(text[start : text.index("\n### ", start)])


@pytest.mark.parametrize(
    "needle",
    [
        "cw skills install --force",
        ".cw-skills-backups",
        "not installed by cw",
        "parent directory is a symlink",
        "manifest",
        *_REMOVED,
        _SCOPED,
    ],
)
def test_upgrading_covers_refusals_and_leftovers(needle: str) -> None:
    assert _norm(needle) in _upgrading_section()


@pytest.mark.parametrize("name", _REMOVED)
def test_removed_commands_are_still_not_shipped(name: str) -> None:
    assert not (_COMMANDS / name).exists()


def test_ship_it_is_still_project_scoped() -> None:
    assert is_project_scoped(_COMMANDS / _SCOPED)


def test_doctor_entry_describes_the_force_remedy() -> None:
    text = _INSTALL.read_text(encoding="utf-8")
    [entry] = [
        line
        for line in text.splitlines()
        if line.startswith("- `[OK/WARN] skills-commands-drift`")
    ]
    assert "Run: cw skills install --force" in entry
