"""Map a finding's plan line to a hashed plan section (R9).

A section runs from a ``## `` heading line (outside any code fence) to the
line before the next one, or to the end of the plan. Its hash is the sha256
of that text, right-stripped, so trailing blank lines and edits to other
sections leave it unchanged. A finding with no line, on a file that is not
the plan, outside the plan, or before its first heading maps to the whole
plan, hashed as the draft fingerprint is.

:func:`plan_sections` lists a draft's sections for the review-round delta
basis (RFC 0024 P3): the preamble (the text before the first heading, after
the leading bookkeeping block) and then each heading's section, in order.
:func:`delta_section_for` maps a finding to one of those entries, the
preamble included, which :func:`section_for` folds into the whole plan.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final

from cw.markdown_fence import classify_lines
from cw.plan_fingerprint import (
    PLAN_DRAFT_RELATIVE_PATH,
    compute_plan_draft_fingerprint,
    leading_bookkeeping_end,
)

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


def _hashed(heading: str | None, lines: list[str]) -> PlanSection:
    body = "\n".join(lines).rstrip()
    return PlanSection(heading, hashlib.sha256(body.encode("utf-8")).hexdigest())


def _heading_section(lines: list[str], headings: list[int], start: int) -> PlanSection:
    """The section opened by the heading at 0-based *start*."""
    end = next((heading for heading in headings if heading > start), len(lines))
    return _hashed(lines[start].rstrip(), lines[start:end])


def _heading_sections(lines: list[str], headings: list[int]) -> tuple[PlanSection, ...]:
    """Hash heading sections using adjacent boundaries in a single pass."""
    return tuple(
        _hashed(
            lines[start].rstrip(),
            lines[
                start : headings[index + 1] if index + 1 < len(headings) else len(lines)
            ],
        )
        for index, start in enumerate(headings)
    )


def section_for(plan_text: str, *, file: str, line: int | None) -> PlanSection:
    """The section of *plan_text* holding 1-based *line* of *file*."""
    whole = PlanSection(None, compute_plan_draft_fingerprint(plan_text))
    lines = plan_text.splitlines()
    if line is None or PurePosixPath(file).as_posix() not in PLAN_FILE_PATHS:
        return whole
    if not 1 <= line <= len(lines):
        return whole
    headings = _headings(lines)
    starts = [heading for heading in headings if heading <= line - 1]
    if not starts:
        return whole
    return _heading_section(lines, headings, starts[-1])


def _body_start(plan_text: str) -> int:
    """The 0-based line index where the leading bookkeeping block ends."""
    return plan_text[: leading_bookkeeping_end(plan_text)].count("\n")


def _preamble(lines: list[str], headings: list[int], body: int) -> PlanSection | None:
    end = headings[0] if headings else len(lines)
    text = lines[body:end]
    if not "\n".join(text).strip():
        return None
    return _hashed(None, text)


def plan_sections(plan_text: str) -> tuple[PlanSection, ...]:
    """The preamble (when non-blank) then each ``## `` section, in plan order."""
    lines = plan_text.splitlines()
    body = _body_start(plan_text)
    headings = [index for index in _headings(lines) if index >= body]
    preamble = _preamble(lines, headings, body)
    sections = _heading_sections(lines, headings)
    return (*([preamble] if preamble is not None else []), *sections)


def delta_section_for(
    plan_text: str, *, file: str, line: int | None
) -> PlanSection | None:
    """The :func:`plan_sections` entry holding 1-based *line* of *file*.

    ``None`` for no line, a file that is not the plan, a line outside the
    plan or a line in the leading bookkeeping block.
    """
    if line is None or PurePosixPath(file).as_posix() not in PLAN_FILE_PATHS:
        return None
    lines = plan_text.splitlines()
    body = _body_start(plan_text)
    if not body < line <= len(lines):
        return None
    headings = [index for index in _headings(lines) if index >= body]
    starts = [heading for heading in headings if heading <= line - 1]
    if starts:
        return _heading_section(lines, headings, starts[-1])
    return _preamble(lines, headings, body)
