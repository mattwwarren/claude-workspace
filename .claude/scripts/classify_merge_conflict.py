#!/usr/bin/env python3
# cw-script-version: 3
"""Gate script: mechanically resolve a narrow, fail-closed set of conflicts (#1850).

Usage (from `/auto-dev-finalize` Step 4c.5, semantic auto-resolve attempt):
    classify_merge_conflict.py resolve --json --conflicted-files \\
        "$(git rev-parse --show-toplevel)/.cw/conflicted-files.txt"

Context: Step 4c.5 used to make exactly one mechanical rebase attempt against
a freshly-conflicted PR and, on failure, park unconditionally with
`blocker.reason: "merge_conflict_post_push"`. A large share of those parks are
conflicts no human would think twice about — two branches appending disjoint
CHANGELOG sections, two branches adding different imports to the same block.

This script is the deterministic half of automating exactly those and nothing
else. It is emphatically NOT a "resolution agent": it classifies each conflict
block by *shape* and by its merge-base span, resolves only two enumerated
categories, and refuses everything else without writing a byte.
`prep-pr.md` Step 1's pre-push refusal to auto-resolve ("a mis-resolved merge
is worse than a surfaced block") is the reasoning this script respects rather
than overrides.

Safe categories, per block (a blank side is refused before either applies):
    import_union — every non-blank line on BOTH sides is an import statement
        (Python `import`/`from ... import`, JS/TS `import ...`). Resolution:
        the union of unique lines in first-seen order (ours, then theirs).
    doc_append — the file path is on the documentation allowlist (see
        `is_doc_path`: CHANGELOG-named files with a doc suffix, or anything under the
        repo-root `docs/` directory — root-anchored, never a bare `.md`
        suffix or a `docs`-named directory nested elsewhere in the tree) and
        both sides are non-empty. Resolution: our block followed by their
        block. Gated by PATH, never by content shape.
        Note: the repo-root `.gitattributes` puts `CHANGELOG.md` on git's
        built-in `union` merge driver, so git resolves CHANGELOG.md
        conflicts before this script ever sees markers. `doc_append` handles
        `docs/` appends; its CHANGELOG handling stays as the fail-closed
        fallback for trees without that attribute. Change one mechanism,
        reconsider the other.

Merge-base span (#3930). A safe-shaped block resolves only when the base
lines git assigns to its span are empty. The script re-renders the conflict
with `git merge-file -p --diff3 --diff-algorithm=histogram --marker-size=40`
from the index stages (stage 2 ours, stage 1 base, stage 3 theirs), matches
each working block to exactly one diff3 hunk (both projections must agree
first), and refuses the block as `base_lines_removed_or_changed` if that
hunk's base section has lines. A base line removed or changed elsewhere in the
file does not refuse the block. No
stage 1 (add/add), a working file that no longer matches its re-render, or a
block that matches no single hunk is `merge_base_unverifiable`: refused.
The whole matched hunk is then judged too, because `git merge` keeps lines both
sides added once, outside the working block. For `import_union` every non-blank
line of both hunk sides must be an import; for `doc_append` each hunk side's
non-blank lines must equal the block's. Otherwise the block is
`shared_lines_outside_block`: refused. A heading git moves out of a docs block
refuses it too.

Blank-side blocks (one side has no non-blank line) are always refused as
`blank_side_block`, with no git needed. Git merges a change only one side made
without a conflict, so a blank side means both sides changed the span, and
keeping the other side can restore a line one side deleted.

What the check cannot see:
    - A deletion the merge base does not show, for example one that a
      squash-merged or cherry-picked parent already removed. That span reads
      as empty, so a block there can still resolve.
    - Move versus delete. A line one side deleted and the other moved can
      survive at its new position, because the span there is empty.
    - A line both sides added that merge-base lines separate from the block.
      Git keeps it once, outside the block's hunk, and it is not judged. So
      wrapping the same existing text two different ways can resolve into
      unbalanced markup, for example two code fence openers and one closer.

Requires git 2.44 or newer (`merge-file --diff-algorithm`); older git exits
129 and the file is refused. Git reads its index with `--literal-pathspecs`
and `-C <the file's parent>`, and ignores `GIT_*` from the environment.

Stdlib-only by design: nothing in `.claude/scripts/` depends on the `cw`
package, and this gate must keep working as a standalone script. Sibling of
`check_plan_scope_conformance.py` (#1779) and `check_impl_guard_staleness.py`
(#1794) in shape, exit convention, and JSON-verdict-to-stdout contract.

Atomic and fail-closed: every block in every named file must classify safe or
the command makes NO writes at all. A partially-resolved working tree is worse
than a parked one, because the caller's revert path is the only thing standing
between a bad resolution and a pushed merge commit.

Exit codes:
    0  — every block classified safe; all files rewritten in place.
    1  — REFUSED: at least one unsafe block. No writes. The caller aborts the
         merge and parks with the unchanged `merge_conflict_post_push`
         sentinel, quoting the verdict in `blocker.details`.
    2  — usage / IO error (unreadable or empty `--conflicted-files` list, or an
         unreadable file named within it). No writes, nothing on stdout. The
         caller treats it exactly like exit 1.

The JSON verdict is written to stdout on exits 0 and 1:
    exit 0: {"safe": true, "resolved_files": [...], "categories": {cat: count}}
    exit 1: {"safe": false, "files": [{"path": ..., "unsafe_blocks": [...]}]}

Without `--json` the same verdict is summarised as a single human-readable
line, so the script is usable by hand during an incident.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

OURS_MARKER = "<<<<<<<"
BASE_MARKER = "|||||||"  # diff3 conflictStyle — rejected in working files
SEP_MARKER = "======="
THEIRS_MARKER = ">>>>>>>"
DIFF3_MARKER_SIZE = (
    40  # the re-render uses 40-character markers so a 7-char line stays content
)

CATEGORY_IMPORT_UNION = "import_union"
CATEGORY_DOC_APPEND = "doc_append"
CATEGORY_UNSAFE = "unsafe"

REASON_NO_MARKERS = "no_conflict_markers"
REASON_MALFORMED = "malformed_conflict_markers"
REASON_UNSAFE_SHAPE = "overlapping_change_in_non_doc_path"
REASON_BLANK_SIDE = "blank_side_block"
REASON_BASE_LINES = "base_lines_removed_or_changed"
REASON_BASE_UNVERIFIABLE = "merge_base_unverifiable"
REASON_SHARED_OUTSIDE = "shared_lines_outside_block"

_STAGE_BASE = 1
_STAGE_OURS = 2
_STAGE_THEIRS = 3

# Matches a Python (`import x`, `from x import y`) or JS/TS (`import {x}`,
# `import type {x}`, `import x from 'y'`) import statement. Leading whitespace
# is tolerated so an indented import block still unions cleanly.
_IMPORT_RE = re.compile(r"^\s*(?:import\b|from\s+\S+\s+import\b)")

_DOC_DIR = "docs"
_CHANGELOG_PREFIX = "CHANGELOG"
# A changelog* name is documentation only with one of these suffixes (#4057).
_CHANGELOG_DOC_SUFFIXES = frozenset({"", ".md", ".rst", ".txt"})


class ConflictParseError(Exception):
    """The file's markers are not a clean conflict sequence."""


class MergeBaseError(Exception):
    """The merge-base span of a file cannot be established with certainty."""


@dataclass(frozen=True)
class ConflictBlock:
    """One conflict span: the two sides, plus the diff3 base section when present."""

    ours: list[str]
    theirs: list[str]
    base: list[str] | None = None


@dataclass
class FileVerdict:
    """Per-file classification result. ``resolved_text`` is None when unsafe."""

    path: str
    resolved_text: str | None = None
    categories: dict[str, int] = field(default_factory=dict)
    unsafe_blocks: list[dict[str, object]] = field(default_factory=list)

    @property
    def safe(self) -> bool:
        return not self.unsafe_blocks


@dataclass(frozen=True)
class _Projection:
    """One side's view of a segment list, with each block's interval in it."""

    ours: list[str]
    theirs: list[str]
    block_ours: list[tuple[int, int]]
    block_theirs: list[tuple[int, int]]


def is_doc_path(path: str) -> bool:
    """Return True if *path* is on the documentation allowlist.

    The allowlist is deliberately narrow and purely path-based: a CHANGELOG
    name with a doc suffix (``""``, ``.md``, ``.rst``, ``.txt``, compared
    case-insensitively), or anything under the **repo-root** ``docs/`` directory.
    The invariant is root anchoring, not "a `docs` path segment anywhere":
    conflicted-file paths arrive repo-relative, so `docs` must be the *first*
    path component. A directory named `docs` nested elsewhere (e.g.
    `.claude/docs/coding/`) is NOT the project's documentation tree, and a bare
    ``.md`` suffix anywhere is not doc-safe. This repo's orchestration prose
    (``.claude/commands/*.md``, ``.claude/skills/**/*.md``, ``CLAUDE.md``) must
    never qualify. Content shape never promotes a source file into this
    category.
    """
    parsed = Path(path)
    if (
        parsed.name.upper().startswith(_CHANGELOG_PREFIX)
        and parsed.suffix.lower() in _CHANGELOG_DOC_SUFFIXES
    ):
        return True
    return bool(parsed.parts) and parsed.parts[0] == _DOC_DIR


def _markers(size: int) -> tuple[str, str, str, str]:
    return ("<" * size, "|" * size, "=" * size, ">" * size)


def _scan_side(
    lines: list[str],
    start: int,
    stop_marker: str,
    forbidden: tuple[str, ...],
) -> tuple[list[str], int]:
    """Collect lines from *start* until *stop_marker*, rejecting *forbidden*."""
    body: list[str] = []
    index = start
    while index < len(lines) and not lines[index].startswith(stop_marker):
        current = lines[index]
        if current.startswith(forbidden):
            message = f"unexpected marker at line {index + 1}: {current!r}"
            raise ConflictParseError(message)
        body.append(current)
        index += 1
    if index >= len(lines):
        message = f"unterminated conflict block: missing {stop_marker!r}"
        raise ConflictParseError(message)
    return body, index


def parse_segments(
    text: str, *, marker_size: int = 7, diff3: bool = False
) -> list[str | ConflictBlock]:
    """Split *text* into literal lines and `ConflictBlock`s, in file order.

    The working file is parsed with the default 7-character markers and no
    base section: a diff3 base marker there is refused. The re-render is parsed
    with ``marker_size=DIFF3_MARKER_SIZE, diff3=True``, which reads the base
    section. Raises `ConflictParseError` on anything that is not a clean
    sequence: a stray marker, a nested opener, or an unterminated block.
    """
    ours_m, base_m, sep_m, theirs_m = _markers(marker_size)
    segments: list[str | ConflictBlock] = []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith((sep_m, theirs_m, base_m)):
            message = f"stray marker at line {index + 1}: {line!r}"
            raise ConflictParseError(message)
        if not line.startswith(ours_m):
            segments.append(line)
            index += 1
            continue
        if diff3:
            ours, index = _scan_side(
                lines, index + 1, base_m, (ours_m, sep_m, theirs_m)
            )
            base, index = _scan_side(
                lines, index + 1, sep_m, (ours_m, theirs_m, base_m)
            )
            theirs, index = _scan_side(
                lines, index + 1, theirs_m, (ours_m, sep_m, base_m)
            )
            segments.append(ConflictBlock(ours=ours, theirs=theirs, base=base))
        else:
            ours, index = _scan_side(
                lines, index + 1, sep_m, (ours_m, theirs_m, base_m)
            )
            theirs, index = _scan_side(
                lines, index + 1, theirs_m, (ours_m, sep_m, base_m)
            )
            segments.append(ConflictBlock(ours=ours, theirs=theirs))
        index += 1
    return segments


def _has_blank_side(ours: list[str], theirs: list[str]) -> bool:
    """True when either side has no non-blank line."""
    return not any(line.strip() for line in ours) or not any(
        line.strip() for line in theirs
    )


def classify_block(path: str, ours: list[str], theirs: list[str]) -> str:
    """Return the shape category for one block, or `unsafe`.

    A blank side is `unsafe` here, before the import and docs tests: without
    that early return, the non-blank side alone would classify as an import
    union or a doc append.
    """
    if _has_blank_side(ours, theirs):
        return CATEGORY_UNSAFE
    ours_body = [line for line in ours if line.strip()]
    theirs_body = [line for line in theirs if line.strip()]
    if all(_IMPORT_RE.match(line) for line in (*ours_body, *theirs_body)):
        return CATEGORY_IMPORT_UNION
    if is_doc_path(path):
        return CATEGORY_DOC_APPEND
    return CATEGORY_UNSAFE


def resolve_block(category: str, ours: list[str], theirs: list[str]) -> list[str]:
    """Render the resolved replacement lines for an already-classified block."""
    if category == CATEGORY_IMPORT_UNION:
        union: list[str] = []
        for line in (*ours, *theirs):
            if line.strip() and line not in union:
                union.append(line)
        return union
    return [*ours, *theirs]


def _git_env() -> dict[str, str]:
    """The environment for git: every ``GIT_*`` stripped, as the other scripts do."""
    return {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }


def _git(directory: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run git in *directory* and return the result; the caller reads the exit status.

    ``merge-file`` exits non-zero on a successful render with conflicts, so no
    exit code is treated as an error here. A launch failure or non-UTF-8
    output raises `MergeBaseError`.
    """
    argv = ["git", "-C", str(directory), "--literal-pathspecs", *args]
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=_git_env(),
            check=False,
        )
    except OSError as exc:
        message = f"could not run git: {exc}"
        raise MergeBaseError(message) from exc
    except UnicodeDecodeError as exc:
        message = "git output is not UTF-8"
        raise MergeBaseError(message) from exc


def _first_line(stderr: str) -> str:
    """The first line of git's stderr.

    A usage failure goes on to print every option. The codex caller keeps only
    the tail of this script's output, so that text would push the reason out.
    """
    return next(iter(stderr.strip().splitlines()), "")


def _stage_blobs(target: Path) -> dict[int, str]:
    """Map each index stage of *target* to its blob id; require stages 2 and 3."""
    result = _git(target.parent, "ls-files", "-u", "-z", "--", target.name)
    if result.returncode != 0:
        message = (
            f"git ls-files failed (exit {result.returncode}):"
            f" {_first_line(result.stderr)}"
        )
        raise MergeBaseError(message)
    stages: dict[int, str] = {}
    for record in result.stdout.split("\0"):
        meta = record.partition("\t")[0].split()
        if len(meta) == 3 and meta[2].isdigit():
            stages[int(meta[2])] = meta[1]
    if _STAGE_OURS not in stages or _STAGE_THEIRS not in stages:
        message = "not an unmerged path with both sides in the index"
        raise MergeBaseError(message)
    return stages


def _render_diff3(target: Path, stages: dict[int, str]) -> str:
    """Re-render the conflict from index blobs with a histogram diff3 base section."""
    result = _git(
        target.parent,
        "merge-file",
        "-p",
        "--diff3",
        "--diff-algorithm=histogram",
        f"--marker-size={DIFF3_MARKER_SIZE}",
        "--object-id",
        stages[_STAGE_OURS],
        stages[_STAGE_BASE],
        stages[_STAGE_THEIRS],
    )
    # 0..127 is the conflict count; a negative code or 128+ is an error.
    if result.returncode < 0 or result.returncode > 127:
        message = (
            f"git merge-file failed (exit {result.returncode}):"
            f" {_first_line(result.stderr)}"
        )
        raise MergeBaseError(message)
    return result.stdout


def _project(segments: list[str | ConflictBlock]) -> _Projection:
    """Build the ours and theirs views of *segments*, with each block's interval."""
    ours: list[str] = []
    theirs: list[str] = []
    block_ours: list[tuple[int, int]] = []
    block_theirs: list[tuple[int, int]] = []
    for segment in segments:
        if isinstance(segment, str):
            ours.append(segment)
            theirs.append(segment)
            continue
        start = len(ours)
        ours.extend(segment.ours)
        block_ours.append((start, len(ours)))
        start = len(theirs)
        theirs.extend(segment.theirs)
        block_theirs.append((start, len(theirs)))
    return _Projection(ours, theirs, block_ours, block_theirs)


def _contains(outer: tuple[int, int], inner: tuple[int, int]) -> bool:
    return outer[0] <= inner[0] and inner[1] <= outer[1]


def _block_entry(
    ordinal: int, reason: str, block: ConflictBlock, detail: str | None = None
) -> dict[str, object]:
    entry: dict[str, object] = {
        "block": ordinal,
        "reason": reason,
        "ours_head": block.ours[0] if block.ours else "",
        "theirs_head": block.theirs[0] if block.theirs else "",
    }
    if detail is not None:
        entry["detail"] = detail
    return entry


def _non_blank(lines: list[str]) -> list[str]:
    return [line for line in lines if line.strip()]


def _hunk_fits(category: str, block: ConflictBlock, hunk: ConflictBlock) -> bool:
    """True when the whole diff3 hunk around *block* still fits *category*.

    Why: ``git merge`` moves lines both sides added out of the working block and
    keeps them once. The block alone can then pass its shape test while
    concatenating it loses or merges content.

    Only the matched hunk is judged, so a shared line that merge-base lines
    separate from the block is not seen (see "What the check cannot see").
    """
    if category == CATEGORY_IMPORT_UNION:
        return all(
            _IMPORT_RE.match(line) for line in _non_blank([*hunk.ours, *hunk.theirs])
        )
    return _non_blank(hunk.ours) == _non_blank(block.ours) and _non_blank(
        hunk.theirs
    ) == _non_blank(block.theirs)


def _check_base_spans(
    target: Path,
    segments: list[str | ConflictBlock],
    candidates: list[tuple[int, ConflictBlock, str]],
) -> list[dict[str, object]]:
    """Refuse each candidate block whose diff3 hunk does not prove it safe.

    A candidate is (ordinal, block, category). It is refused when it is
    unmatched, when its merge-base span has lines, or when the hunk does not fit
    its category.

    Raises `MergeBaseError` when the whole file's merge base cannot be
    established. Otherwise returns one entry per refused block (possibly none).
    """
    stages = _stage_blobs(target)
    if _STAGE_BASE not in stages:
        message = "no merge-base version (index stage 1) of this path"
        raise MergeBaseError(message)
    rendered_text = _render_diff3(target, stages)
    try:
        rendered = parse_segments(
            rendered_text, marker_size=DIFF3_MARKER_SIZE, diff3=True
        )
    except ConflictParseError as exc:
        message = "diff3 render could not be parsed"
        raise MergeBaseError(message) from exc

    working = _project(segments)
    hunks = _project(rendered)
    if working.ours != hunks.ours or working.theirs != hunks.theirs:
        message = "working file does not match a diff3 re-render of the index"
        raise MergeBaseError(message)
    hunk_blocks = [seg for seg in rendered if isinstance(seg, ConflictBlock)]

    entries: list[dict[str, object]] = []
    for ordinal, block, category in candidates:
        index = ordinal - 1
        matches = [
            hunk
            for hunk in range(len(hunk_blocks))
            if _contains(hunks.block_ours[hunk], working.block_ours[index])
            and _contains(hunks.block_theirs[hunk], working.block_theirs[index])
        ]
        if len(matches) != 1:
            detail = "block does not match exactly one diff3 hunk"
            entries.append(
                _block_entry(ordinal, REASON_BASE_UNVERIFIABLE, block, detail)
            )
            continue
        base = hunk_blocks[matches[0]].base or []
        if base:
            detail = (
                f"{len(base)} merge-base line(s) in this block's span"
                " were removed or changed"
            )
            entries.append(_block_entry(ordinal, REASON_BASE_LINES, block, detail))
            continue
        if not _hunk_fits(category, block, hunk_blocks[matches[0]]):
            detail = (
                "git kept lines both sides share outside this block,"
                " and they do not fit its category"
            )
            entries.append(_block_entry(ordinal, REASON_SHARED_OUTSIDE, block, detail))
    return entries


def classify_file(path: str, text: str, target: Path) -> FileVerdict:
    """Classify (and, if wholly safe, resolve) one conflicted file's content.

    *target* is the file on disk, used only to read its index stages and
    re-render it. Git runs only when at least one block is safe-shaped.
    """
    verdict = FileVerdict(path=path)
    try:
        segments = parse_segments(text)
    except ConflictParseError as exc:
        verdict.unsafe_blocks.append(
            {"block": None, "reason": REASON_MALFORMED, "detail": str(exc)}
        )
        return verdict

    blocks = [seg for seg in segments if isinstance(seg, ConflictBlock)]
    if not blocks:
        verdict.unsafe_blocks.append({"block": None, "reason": REASON_NO_MARKERS})
        return verdict

    categories: list[str] = []
    candidates: list[tuple[int, ConflictBlock, str]] = []
    for ordinal, block in enumerate(blocks, start=1):
        category = classify_block(path, block.ours, block.theirs)
        categories.append(category)
        if category != CATEGORY_UNSAFE:
            candidates.append((ordinal, block, category))
            continue
        reason = (
            REASON_BLANK_SIDE
            if _has_blank_side(block.ours, block.theirs)
            else REASON_UNSAFE_SHAPE
        )
        verdict.unsafe_blocks.append(_block_entry(ordinal, reason, block))

    if candidates:
        try:
            verdict.unsafe_blocks.extend(
                _check_base_spans(target, segments, candidates)
            )
        except MergeBaseError as exc:
            verdict.unsafe_blocks.append(
                {"block": None, "reason": REASON_BASE_UNVERIFIABLE, "detail": str(exc)}
            )

    if verdict.unsafe_blocks:
        return verdict

    resolved: list[str] = []
    block_index = 0
    for segment in segments:
        if isinstance(segment, str):
            resolved.append(segment)
            continue
        category = categories[block_index]
        block_index += 1
        verdict.categories[category] = verdict.categories.get(category, 0) + 1
        resolved.extend(resolve_block(category, segment.ours, segment.theirs))

    trailer = "\n" if text.endswith("\n") else ""
    verdict.resolved_text = "\n".join(resolved) + trailer
    return verdict


def _fail(message: str) -> int:
    print(f"classify_merge_conflict: {message}", file=sys.stderr)
    return 2


def _read_conflicted_paths(listing: Path) -> list[str] | None:
    try:
        raw = listing.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        _fail(f"could not read --conflicted-files {listing}: {exc}")
        return None
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _summarize(verdicts: list[FileVerdict], *, safe: bool) -> str:
    if safe:
        categories = _aggregate_categories(verdicts)
        detail = ", ".join(
            f"{name}={count}" for name, count in sorted(categories.items())
        )
        return f"classify_merge_conflict: resolved {len(verdicts)} file(s) — {detail}"
    unsafe_files = [v for v in verdicts if not v.safe]
    blocks = sum(len(v.unsafe_blocks) for v in unsafe_files)
    return (
        f"classify_merge_conflict: refused — {blocks} unsafe block(s) across"
        f" {len(unsafe_files)} file(s): {', '.join(v.path for v in unsafe_files)}"
    )


def _aggregate_categories(verdicts: list[FileVerdict]) -> dict[str, int]:
    totals: dict[str, int] = {}
    for verdict in verdicts:
        for name, count in verdict.categories.items():
            totals[name] = totals.get(name, 0) + count
    return totals


def _emit(payload: dict[str, object], summary: str, *, as_json: bool) -> None:
    print(json.dumps(payload, indent=2) if as_json else summary)


def cmd_resolve(args: argparse.Namespace) -> int:
    """Classify every named file and, only if all are safe, rewrite them."""
    paths = _read_conflicted_paths(Path(args.conflicted_files))
    if paths is None:
        return 2
    if not paths:
        return _fail(
            f"--conflicted-files {args.conflicted_files} named no files —"
            " nothing to resolve"
        )

    verdicts: list[FileVerdict] = []
    for path in paths:
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return _fail(f"could not read conflicted file {path}: {exc}")
        verdicts.append(classify_file(path, text, Path(path)))

    if any(not verdict.safe for verdict in verdicts):
        payload: dict[str, object] = {
            "safe": False,
            "files": [
                {"path": verdict.path, "unsafe_blocks": verdict.unsafe_blocks}
                for verdict in verdicts
                if not verdict.safe
            ],
        }
        _emit(payload, _summarize(verdicts, safe=False), as_json=args.json)
        return 1

    # Stage every write before performing any of them: "safe" is an
    # all-or-nothing verdict, so a half-rewritten working tree must be
    # impossible even if a defect made one resolution come back empty.
    pending: list[tuple[Path, str]] = []
    for verdict in verdicts:
        if verdict.resolved_text is None:
            return _fail(
                f"internal error: {verdict.path} classified safe but produced"
                " no resolution"
            )
        pending.append((Path(verdict.path), verdict.resolved_text))
    for target, content in pending:
        target.write_text(content, encoding="utf-8")

    _emit(
        {
            "safe": True,
            "resolved_files": [verdict.path for verdict in verdicts],
            "categories": _aggregate_categories(verdicts),
        },
        _summarize(verdicts, safe=True),
        as_json=args.json,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the gate. Return 0 (resolved), 1 (refused), or 2 (usage/IO error)."""
    parser = argparse.ArgumentParser(
        description=(
            "Mechanically resolve merge conflicts of two enumerated shapes with an"
            " empty merge-base span, and refuse everything else without writing."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    resolve_parser = subparsers.add_parser(
        "resolve",
        help="Classify and, if wholly safe, resolve the named conflicted files",
    )
    resolve_parser.add_argument(
        "--conflicted-files",
        required=True,
        help=(
            "Path to a newline-delimited list of conflicted files"
            " (git diff --name-only --diff-filter=U)"
        ),
    )
    resolve_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the machine-readable JSON verdict instead of a summary line",
    )
    args = parser.parse_args(argv)
    return cmd_resolve(args)


if __name__ == "__main__":
    sys.exit(main())
