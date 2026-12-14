"""Map a finding's plan line to a hashed plan section (R9).

A section runs from a ``## `` heading line (outside any code fence) to the
line before the next one, or to the end of the plan. Its hash is the sha256
of that text, right-stripped, so trailing blank lines and edits to other
sections leave it unchanged. A finding with no line, on a file that is not
the plan, outside the plan, or before its first heading maps to the whole
plan, hashed as the draft fingerprint is.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final

from cw.markdown_fence import classify_lines
from cw.plan_fingerprint import PLAN_DRAFT_RELATIVE_PATH, compute_plan_draft_fingerprint

#: The plan paths a station finding may name.
PLAN_FILE_PATHS: Final = frozenset({".cw/plan.md", PLAN_DRAFT_RELATIVE_PATH.as_posix()})

_HEADING_PREFIX: Final = "## "


@dataclass(frozen=True)
class PlanSection:
    """A plan section's heading (``None`` for the whole plan) and sha256."""

    heading: str | None
    sha256: str


def _headings(lines: list[str]) -> list[int]:
    """The 0-based indexes of the ``## `` heading lines outside fences."""
    kinds = classify_lines(lines)
    return [
        index
        for index, (line, kind) in enumerate(zip(lines, kinds, strict=True))
        if kind == "text" and line.startswith(_HEADING_PREFIX)
    ]


def section_for(plan_text: str, *, file: str, line: int | None) -> PlanSection:
    """The section of *plan_text* holding 1-based *line* of *file*."""
    whole = PlanSection(None, compute_plan_draft_fingerprint(plan_text))
    lines = plan_text.splitlines()
    if line is None or PurePosixPath(file).as_posix() not in PLAN_FILE_PATHS:
        return whole
    if not 1 <= line <= len(lines):
        return whole
    headings = _headings(lines)
    index = line - 1
    starts = [heading for heading in headings if heading <= index]
    if not starts:
        return whole
    start = starts[-1]
    end = next((heading for heading in headings if heading > start), len(lines))
    body = "\n".join(lines[start:end]).rstrip()
    return PlanSection(
        lines[start].rstrip(), hashlib.sha256(body.encode("utf-8")).hexdigest()
    )
