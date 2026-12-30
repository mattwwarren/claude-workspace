"""Shared helpers for the skills installer tests.

Holds the bash-installer runner (moved from ``tests/test_install_skills.py``)
and the builders that lay out a packaged skills bundle, a fake checkout and a
bash-shaped checkout install, so the installer, doctor and interop tests share
one picture of each layout.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

_REPO = Path(__file__).parent.parent
_REAL_SCRIPT = _REPO / "scripts" / "install-skills.sh"
_REAL_EXCLUDED_SCRIPTS_FILE = _REPO / "scripts" / "excluded-scripts.txt"

# A tree spec maps a path relative to one root to its text content.
TreeSpec = dict[str, str]


def _scaffold_fake_install(tmp_path: Path, fake_repo: Path) -> Path:
    """Mirror the scripts/ directory layout expected by install-skills.sh.

    install-skills.sh derives PROJECT_DIR as dirname(dirname(BASH_SOURCE[0])).
    We place a copy of the script at <fake_repo>/scripts/install-skills.sh so
    that PROJECT_DIR resolves to <fake_repo>, which already has .claude/ set up
    by the caller. The real excluded-scripts.txt is copied alongside it so the
    installer reads the same script exclusions the real one would. Project
    scope for commands and agents comes from each file's frontmatter.

    Returns the path to the executable script copy.
    """
    if not _REAL_SCRIPT.exists():
        pytest.fail(f"install-skills.sh not found at {_REAL_SCRIPT}")
    scripts_dir = fake_repo / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    script_copy = scripts_dir / "install-skills.sh"
    shutil.copy2(str(_REAL_SCRIPT), str(script_copy))
    script_copy.chmod(0o755)
    if _REAL_EXCLUDED_SCRIPTS_FILE.exists():
        shutil.copy2(
            str(_REAL_EXCLUDED_SCRIPTS_FILE),
            str(scripts_dir / "excluded-scripts.txt"),
        )
    return script_copy


def _run(
    script: Path, fake_home: Path, *extra_args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script), *extra_args],
        capture_output=True,
        text=True,
        env={**os.environ, "HOME": str(fake_home)},
        check=False,
    )


def _write_tree(root: Path, spec: TreeSpec) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in spec.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _write_skills(root: Path, skills: dict[str, TreeSpec]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for name, spec in skills.items():
        _write_tree(root / name, spec)


def make_data_dir(
    root: Path,
    *,
    commands: TreeSpec,
    agents: TreeSpec,
    skills: dict[str, TreeSpec],
    scripts: TreeSpec,
    excluded: tuple[str, ...] = (),
) -> Path:
    """Build the packaged ``cw/data`` layout under *root*; return *root*."""
    _write_tree(root / "commands", commands)
    _write_tree(root / "agents", agents)
    _write_skills(root / "skills", skills)
    _write_tree(root / "scripts", scripts)
    (root / "excluded-scripts.txt").write_text(
        "".join(f"{name}\n" for name in excluded), encoding="utf-8"
    )
    return root


def make_fake_checkout(
    root: Path,
    *,
    commands: TreeSpec,
    agents: TreeSpec,
    skills: dict[str, TreeSpec],
    scripts: TreeSpec,
    excluded: tuple[str, ...] = (),
) -> Path:
    """Write the same content as a checkout's ``.claude/`` trees.

    Returns the path of the checkout's ``scripts/install-skills.sh`` copy.
    """
    claude = root / ".claude"
    _write_tree(claude / "commands", commands)
    _write_tree(claude / "agents", agents)
    _write_skills(claude / "skills", skills)
    _write_tree(claude / "scripts", scripts)
    script = _scaffold_fake_install(root.parent, root)
    (root / "scripts" / "excluded-scripts.txt").write_text(
        "".join(f"{name}\n" for name in excluded), encoding="utf-8"
    )
    return script


def wheel_force_include() -> dict[str, str]:
    """Return the wheel force-include table from ``pyproject.toml``."""
    data = tomllib.loads((_REPO / "pyproject.toml").read_text(encoding="utf-8"))
    table = data["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    return {str(k): str(v) for k, v in table.items()}


def data_dir_from_repo(dest: Path) -> Path:
    """Build the packaged layout under *dest* the way the wheel does."""
    prefix = "cw/data/"
    for source, target in wheel_force_include().items():
        if not target.startswith(prefix):
            continue
        src = _REPO / source
        out = dest / target[len(prefix) :]
        if src.is_dir():
            shutil.copytree(
                src, out, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
            )
        else:
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, out)
    return dest


def make_checkout_install(
    claude_home: Path, checkout: Path, entries: tuple[str, ...]
) -> None:
    """Create bash-shaped links for *entries* into *checkout* plus a manifest."""
    for entry in entries:
        link = claude_home / entry
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(checkout / ".claude" / entry)
    (claude_home / ".cw-skills-manifest").write_text(
        "".join(f"{entry}\n" for entry in entries), encoding="utf-8"
    )


def snapshot_tree(path: Path) -> dict[str, bytes]:
    """Return relpath -> bytes for every regular file under *path*."""
    return {
        str(p.relative_to(path)): p.read_bytes()
        for p in sorted(path.rglob("*"))
        if p.is_file() and not p.is_symlink()
    }
