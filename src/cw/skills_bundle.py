"""The skills, commands, agents and scripts cw installs into ``~/.claude``.

One module so that ``scripts/install-skills.sh``'s rules, the packaged-bundle
installer and ``cw doctor`` share one definition of what is installable.

Project scope is a frontmatter key, ``project-scope: true``, read line by line
exactly as the bash installer's awk reads it: shipped command frontmatter is
not always valid YAML, so no YAML parser is used.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

_FRONTMATTER_FENCE = "---"
_PROJECT_SCOPE_LINE = re.compile(r"^project-scope:[ \t]*true[ \t]*$")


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
