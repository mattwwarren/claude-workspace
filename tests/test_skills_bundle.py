"""Tests for cw.skills_bundle: project scope and the packaged asset list."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from cw import skills_bundle
from cw.skills_bundle import (
    is_project_scoped,
    load_bundle,
    packaged_data_dir,
    read_exclusions,
)
from tests._shared.workflow_text import _REPO_ROOT
from tests._skills_bundle_helpers import make_data_dir, wheel_force_include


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


_SCOPED = "---\nproject-scope: true\n---\n"


def _data(tmp_path: Path) -> Path:
    return make_data_dir(
        tmp_path / "data",
        commands={"a.md": "# a\n", "ship-it.md": f"{_SCOPED}# s\n"},
        agents={"r.md": "# r\n", "spike.md": f"{_SCOPED}# spike\n"},
        skills={
            "one": {"SKILL.md": "# one\n", "scripts/run.sh": "#!/bin/sh\n"},
            "two": {"SKILL.md": "# two\n"},
        },
        scripts={
            "tool.py": "#!/usr/bin/env python3\n",
            "utils/paths.py": "# paths\n",
            "check_imports.py": "# gate\n",
            "utils/local.py": "# local\n",
        },
        excluded=("check_imports.py", "utils/local.py"),
    )


def test_load_bundle_enumerates_relpaths_and_entries(tmp_path: Path) -> None:
    data = _data(tmp_path)

    bundle = load_bundle(data)

    assert bundle is not None
    assert [(a.relpath, a.entry) for a in bundle.assets] == [
        ("scripts/tool.py", "scripts/tool.py"),
        ("scripts/utils/paths.py", "scripts/utils/paths.py"),
        ("agents/r.md", "agents/r.md"),
        ("skills/one/SKILL.md", "skills/one"),
        ("skills/one/scripts/run.sh", "skills/one"),
        ("skills/two/SKILL.md", "skills/two"),
        ("commands/a.md", "commands/a.md"),
    ]
    assert bundle.assets[0].source == data / "scripts" / "tool.py"


def test_load_bundle_skips_bytecode(tmp_path: Path) -> None:
    data = _data(tmp_path)
    (data / "scripts" / "__pycache__").mkdir()
    (data / "scripts" / "__pycache__" / "tool.cpython-313.pyc").write_bytes(b"\0")
    (data / "skills" / "one" / "stray.pyc").write_bytes(b"\0")

    bundle = load_bundle(data)

    assert bundle is not None
    relpaths = [a.relpath for a in bundle.assets]
    assert not [r for r in relpaths if "__pycache__" in r or r.endswith(".pyc")]


def test_load_bundle_honours_excluded_scripts(tmp_path: Path) -> None:
    bundle = load_bundle(_data(tmp_path))

    assert bundle is not None
    relpaths = {a.relpath for a in bundle.assets}
    assert "scripts/check_imports.py" not in relpaths
    assert "scripts/utils/local.py" not in relpaths


def test_load_bundle_counts_skips(tmp_path: Path) -> None:
    bundle = load_bundle(_data(tmp_path))

    assert bundle is not None
    assert bundle.project_scoped == 2
    assert bundle.excluded_scripts == 2


@pytest.mark.parametrize(
    "part", ["scripts", "agents", "skills", "commands", "excluded-scripts.txt"]
)
def test_load_bundle_none_when_a_part_is_missing(tmp_path: Path, part: str) -> None:
    data = _data(tmp_path)
    target = data / part
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()

    assert load_bundle(data) is None


def test_load_bundle_defaults_to_packaged_data_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _data(tmp_path)
    monkeypatch.setattr(skills_bundle, "packaged_data_dir", lambda: data)

    assert load_bundle() is not None


def test_packaged_data_dir_is_cw_data() -> None:
    assert packaged_data_dir().parts[-2:] == ("cw", "data")


def test_wheel_maps_every_unscoped_command_and_no_scoped_one() -> None:
    force = wheel_force_include()
    commands = _REPO_ROOT / ".claude" / "commands"
    unscoped = {
        f".claude/commands/{path.name}": f"cw/data/commands/{path.name}"
        for path in commands.glob("*.md")
        if not is_project_scoped(path)
    }

    mapped = {k: v for k, v in force.items() if k.startswith(".claude/commands/")}

    assert mapped == unscoped
    assert ".claude/commands" not in force
    assert force[".claude/agents"] == "cw/data/agents"
    assert force[".claude/skills"] == "cw/data/skills"
    assert force[".claude/scripts"] == "cw/data/scripts"
    assert force["scripts/excluded-scripts.txt"] == "cw/data/excluded-scripts.txt"
