"""The skills, commands, agents and scripts cw installs into ``~/.claude``.

One module so that ``scripts/install-skills.sh``'s rules, the packaged-bundle
installer (``cw skills install``) and ``cw doctor`` share one definition of
what is installable.

A wheel carries the four ``.claude`` trees under ``cw/data/`` (see the
force-include table in ``pyproject.toml``) together with
``excluded-scripts.txt``. An editable or source-tree run has none of them, and
``load_bundle`` returns None there.

Project scope is a frontmatter key, ``project-scope: true``, read line by line
exactly as the bash installer's awk reads it: shipped command frontmatter is
not always valid YAML, so no YAML parser is used.
"""

from __future__ import annotations

import importlib.resources
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import cw

# The installable roots under ``cw/data`` and ``~/.claude``; also the order in
# which ``cw skills install`` installs them.
ASSET_ROOTS: Final = ("scripts", "agents", "skills", "commands")

# Packaged copy of ``scripts/excluded-scripts.txt``.
EXCLUDED_SCRIPTS_NAME: Final = "excluded-scripts.txt"

_FRONTMATTER_FENCE = "---"
_PROJECT_SCOPE_LINE = re.compile(r"^project-scope:[ \t]*true[ \t]*$")
_DOC_ROOTS = frozenset({"commands", "agents"})
_SKILLS_ROOT = "skills"
_BYTECODE_DIR = "__pycache__"
_BYTECODE_SUFFIX = ".pyc"


@dataclass(frozen=True)
class BundleAsset:
    """One shipped file.

    ``relpath`` is its path under ``~/.claude`` (``skills/x/SKILL.md``);
    ``entry`` is the manifest entry that owns it, at the bash installer's
    granularity (``skills/x``; a file's own relpath everywhere else).
    """

    relpath: str
    entry: str
    source: Path


@dataclass(frozen=True)
class SkillsBundle:
    """Every shipped file, plus how many were left out and why."""

    assets: tuple[BundleAsset, ...]
    project_scoped: int
    excluded_scripts: int


def packaged_data_dir() -> Path:
    """Return the installed package's ``cw/data`` directory."""
    return Path(str(importlib.resources.files("cw").joinpath("data")))


def checkout_root() -> Path | None:
    """Return the source checkout owning this cw package, if editable."""
    package_dir = Path(cw.__file__).resolve().parent
    root = package_dir.parent.parent
    if package_dir != root / "src" / "cw" or not (root / "pyproject.toml").is_file():
        return None
    return root


def is_project_scoped(path: Path) -> bool:
    """True when *path*'s frontmatter carries ``project-scope: true``.

    The first line must be exactly ``---``; the key must sit on its own line
    before the closing ``---``. A missing file is not project-scoped.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    lines = text.split("\n")
    if lines[0] != _FRONTMATTER_FENCE:
        return False
    for line in lines[1:]:
        if line == _FRONTMATTER_FENCE:
            return False
        if _PROJECT_SCOPE_LINE.match(line):
            return True
    return False


def read_exclusions(path: Path) -> frozenset[str]:
    """Read one installer exclusion list; a missing file excludes nothing.

    Only a missing file fails open. Other ``OSError`` subtypes propagate rather
    than silently disabling an exclusion.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return frozenset()
    return frozenset(line for line in lines if line)


def _is_bytecode(rel: Path) -> bool:
    return _BYTECODE_DIR in rel.parts or rel.suffix == _BYTECODE_SUFFIX


def _tree_files(root: Path) -> list[Path]:
    """Every regular file under *root*, bytecode left out, sorted by relpath."""
    return sorted(
        (
            path
            for path in root.rglob("*")
            if path.is_file() and not _is_bytecode(path.relative_to(root))
        ),
        key=lambda path: path.relative_to(root).as_posix(),
    )


def _doc_assets(data_dir: Path, root: str) -> tuple[list[BundleAsset], int]:
    assets: list[BundleAsset] = []
    scoped = 0
    for path in sorted((data_dir / root).glob("*.md")):
        if not path.is_file():
            continue
        if is_project_scoped(path):
            scoped += 1
            continue
        relpath = f"{root}/{path.name}"
        assets.append(BundleAsset(relpath=relpath, entry=relpath, source=path))
    return assets, scoped


def _skill_assets(data_dir: Path) -> list[BundleAsset]:
    assets: list[BundleAsset] = []
    skills = data_dir / _SKILLS_ROOT
    for skill_dir in sorted(path for path in skills.iterdir() if path.is_dir()):
        entry = f"{_SKILLS_ROOT}/{skill_dir.name}"
        assets.extend(
            BundleAsset(
                relpath=f"{entry}/{path.relative_to(skill_dir).as_posix()}",
                entry=entry,
                source=path,
            )
            for path in _tree_files(skill_dir)
        )
    return assets


def _script_assets(
    data_dir: Path, excluded: frozenset[str]
) -> tuple[list[BundleAsset], int]:
    assets: list[BundleAsset] = []
    skipped = 0
    scripts = data_dir / "scripts"
    for path in _tree_files(scripts):
        rel = path.relative_to(scripts).as_posix()
        if rel in excluded:
            skipped += 1
            continue
        relpath = f"scripts/{rel}"
        assets.append(BundleAsset(relpath=relpath, entry=relpath, source=path))
    return assets, skipped


def load_bundle(data_dir: Path | None = None) -> SkillsBundle | None:
    """Enumerate the packaged bundle, or None when any part of it is absent.

    *data_dir* defaults to ``packaged_data_dir()``. Assets come in
    ``ASSET_ROOTS`` order and are sorted within each root.
    """
    root = packaged_data_dir() if data_dir is None else data_dir
    exclusions_file = root / EXCLUDED_SCRIPTS_NAME
    if not exclusions_file.is_file() or not all(
        (root / name).is_dir() for name in ASSET_ROOTS
    ):
        return None
    assets: list[BundleAsset] = []
    scoped = 0
    skipped = 0
    for name in ASSET_ROOTS:
        if name in _DOC_ROOTS:
            docs, scoped_here = _doc_assets(root, name)
            assets.extend(docs)
            scoped += scoped_here
        elif name == _SKILLS_ROOT:
            assets.extend(_skill_assets(root))
        else:
            scripts, skipped = _script_assets(root, read_exclusions(exclusions_file))
            assets.extend(scripts)
    return SkillsBundle(
        assets=tuple(assets), project_scoped=scoped, excluded_scripts=skipped
    )
