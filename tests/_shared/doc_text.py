"""Readers for Markdown pages that tests pin: file text, headings and sections."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from scripts.inventory_cw_usage import split_fences

if TYPE_CHECKING:
    from pathlib import Path


def read_doc(path: Path) -> str:
    """The UTF-8 text of the page at *path*."""
    return path.read_text(encoding="utf-8")


def flatten(text: str) -> str:
    """*text* with each run of whitespace as one space, so line wraps don't matter."""
    return " ".join(text.split())


def headings(text: str, level: int) -> list[str]:
    """Every heading line of exactly *level* ``#``, in order, outside fenced blocks."""
    prose, _ = split_fences(text)
    return re.findall(rf"^#{{{level}}} .+$", prose, flags=re.MULTILINE)


def section(text: str, heading: str) -> str:
    """The body of the ``##`` *heading*, up to the next one. It must exist."""
    _, _, rest = text.partition(f"\n{heading}\n")
    assert rest, f"no section {heading!r}"
    return rest.split("\n## ", 1)[0]
