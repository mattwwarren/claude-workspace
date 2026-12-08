"""Tests for cw.skills_bundle: project scope and the packaged asset list."""

from __future__ import annotations

from pathlib import Path

import pytest

from cw.skills_bundle import is_project_scoped, read_exclusions
from tests._shared.workflow_text import _REPO_ROOT


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("---\nproject-scope: true\n---\nbody\n", True),
        ("---\ndescription: x\nproject-scope:\ttrue  \n---\n", True),
        ("---\nproject-scope: false\n---\n", False),
        ("# no frontmatter\nproject-scope: true\n", False),
        ("---\ndescription: x\n---\nproject-scope: true\n", False),
        (
            "---\nargument-hint: [--plan <p>] [--x ...]\nproject-scope: true\n---\n",
            True,
        ),
        ("---\n project-scope: true\n---\n", False),
        ("---\nproject-scope: true", True),
        ("", False),
    ],
    ids=[
        "true",
        "tab-and-trailing-space",
        "false",
        "no-frontmatter",
        "key-only-in-body",
        "invalid-yaml-frontmatter",
        "indented-key",
        "unclosed-frontmatter",
        "empty-file",
    ],
)
def test_is_project_scoped_table(tmp_path: Path, text: str, expected: bool) -> None:
    doc = tmp_path / "doc.md"
    doc.write_text(text, encoding="utf-8")

    assert is_project_scoped(doc) is expected


def test_is_project_scoped_missing_file_is_false(tmp_path: Path) -> None:
    assert is_project_scoped(tmp_path / "absent.md") is False


def test_repo_project_scoped_set() -> None:
    claude = _REPO_ROOT / ".claude"
    scoped = sorted(
        str(path.relative_to(claude))
        for root in ("commands", "agents")
        for path in (claude / root).glob("*.md")
        if is_project_scoped(path)
    )

    assert scoped == ["agents/spike-isolated.md", "commands/ship-it.md"]


def test_read_exclusions_skips_blank_lines(tmp_path: Path) -> None:
    listing = tmp_path / "excluded.txt"
    listing.write_text("a.py\n\nutils/b.py\n", encoding="utf-8")

    assert read_exclusions(listing) == frozenset({"a.py", "utils/b.py"})


def test_read_exclusions_missing_file_is_empty(tmp_path: Path) -> None:
    assert read_exclusions(tmp_path / "absent.txt") == frozenset()
