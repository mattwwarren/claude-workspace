"""Parse the plan's ``## Files Modified`` manifest (#1905).

The codex plan/impl stages and ``cw review consolidate`` use this to read the
plan's file manifest. Per #1881, ``## Files Modified`` is the plan's *complete*
file inventory — every test file and mechanical companion, not a source-only
subset — so it is the right manifest for scope checks. (It was introduced for
the removed aider-based local executor's ``--file`` pre-flight, #3995.)

MIRRORED, NOT SHARED. ``.claude/scripts/check_plan_scope_conformance.py``
(``_parse_files_modified`` and its ``_extract_path_token`` / ``_looks_like_path``
helpers) implements the identical algorithm and is the origin of this copy. It
cannot be imported from here: ``.claude/scripts/`` is excluded from the ``cw``
wheel (``pyproject.toml``'s ``packages = ["src/cw"]``) and must stay a
dependency-free stdlib script so the gate runs in client repos that do not have
``cw`` installed. That script already establishes this exact idiom in reverse —
its ``_load_scope_thresholds`` re-implements rather than imports
``cw.codex_review._context``'s fallback-gate loader for the same reason.
**The two copies must be kept in lockstep by hand**; ``tests/test_plan_files.py``
and ``tests/test_check_plan_scope_conformance.py`` assert against a shared
fixture builder (``tests/_shared/review_builders.py::_plan_text``) so drift
shows up as a failing test in one suite but not the other. As of #1917, both
copies are code-fence-aware (``` and ~~~, including indented fence markers) —
keep them in lockstep by hand going forward. Nested-bullet resolution (#2909)
is the same two-copy contract: ``_indent_width`` and ``_resolve_nested_path``
are mirrored, and ``tests/test_plan_files_nested_bullets.py`` feeds one plan
text to both parsers and asserts equal output.

SCOPE TIER (#2767). The module also parses the plan's ``**Scope tier:**``
marker (:func:`parse_plan_scope_tier`) and resolves the tier a review sentinel
carries (:func:`resolve_review_scope_tier`). The marker has one writer and
several readers, all kept in lockstep by hand: ``auto-dev-plan.md`` Step 1g
writes it; ``auto-dev-impl.md``, ``auto-dev-review.md`` and
``auto-dev-finalize.md`` read it as agent prose; and this parser reads it for
the codex review clean tail and the gate recipe's tier check. A change to the
marker's wording must move all of them together.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from cw.auto_dev_result import SCOPE_TIER_LARGE, SCOPE_TIER_SMALL

if TYPE_CHECKING:
    from cw.auto_dev_result import ScopeTier

# The pre-v4 diff-stat rule: a branch is small iff it touches at most this
# many files AND at most this many lines. Since v4 the Claude-native stages
# classify the tier by forbidden-area risk only (``auto-dev-plan.md`` Step
# 1d). Two callers still size by numbers: the codex ship path when
# ``.cw/plan.md`` carries no marker and the row has no hint, and the review
# gate recipe, which passes no plan text on purpose and re-derives the tier
# from ``scope_hint`` and the measured numbers alone. A size-only ``large``
# from here only ever reaches the gate recipes, which release it without a
# person. Retiring this rule is #2846. The same numbers also back the advisory
# ``large_diff`` flag (:func:`is_large_diff`) that scales the codex reviewer
# roster (#2086), so retiring the tier rule must keep that predicate.
SMALL_TIER_MAX_FILES = 10
SMALL_TIER_MAX_LINES = 500


def is_large_diff(files: int, lines: int) -> bool:
    """Whether a ``(files, lines)`` diff stat is ``large_diff`` (#2086).

    Over :data:`SMALL_TIER_MAX_FILES` files OR over
    :data:`SMALL_TIER_MAX_LINES` lines: the Python twin of the one prose
    definition in ``auto-dev.md`` (*Size is advisory*). Advisory only: it
    scales how much review runs and never parks a gate.
    """
    return files > SMALL_TIER_MAX_FILES or lines > SMALL_TIER_MAX_LINES


# The canonical Stage 1g marker line. Looser phrasings (``tier: small``,
# ``**Scope:** Small``) are deliberately not matched: they fall through to the
# later tier sources, which is the conservative direction.
_SCOPE_TIER_MARKER = re.compile(
    r"^\s*\*\*Scope tier:\*\*\s*(small|large)\b", re.IGNORECASE
)

# The canonical heading is "## Files Modified", but real plans have used
# variant wording (e.g. "## Files touched, with estimated line deltas", #1784),
# so the match is on the prefix, not the full literal.
_FILES_HEADING_PREFIX = "## Files"

# A bullet's or table cell's first token counts as a path only if it looks like
# one. This is what lets prose bullets ("- Note that nothing else is touched")
# and table header/separator rows ("| File |", "|---|---|") sit under the
# heading without being counted as files.
_PATH_MARKERS = ("/", ".")
_STRIP_CHARS = "`*'\",;:()[]"  # no "_": it can be part of a filename

# A markdown table row needs at least a leading and a trailing pipe before its
# first cell can be read as a path. Named here (the mirrored script inlines the
# literal) because src/ is linted under PLR2004, which forbids the magic value.
_MIN_TABLE_PIPES = 2

# Plans routinely *illustrate* a files-modified section inside a fenced block
# (this ticket's own plan does), so fenced lines are dropped before parsing —
# otherwise the illustration is mistaken for the real manifest. The mirrored
# gate script (``.claude/scripts/check_plan_scope_conformance.py``) now has
# its own ``_strip_fenced_lines``/``_FENCE_MARKERS`` mirroring this one (#1917).
_FENCE_MARKERS = ("```", "~~~")


def _looks_like_path(token: str) -> bool:
    """Return True if *token* is plausibly a repo-relative file path."""
    if not token or token in {".", "..", "/"}:
        return False
    if any(ch.isspace() for ch in token):
        return False
    return any(marker in token for marker in _PATH_MARKERS)


def _strip_decoration(token: str) -> str:
    """Strip markdown/punctuation decoration without eating a filename's ``_``."""
    # Whatever sits before an opening backtick is decoration; inside the span
    # every underscore belongs to the name.
    head = token.lstrip("*_'\",;:()[]")
    if head.startswith("`"):
        return head.lstrip("`").partition("`")[0].strip(_STRIP_CHARS)
    while True:
        bare = token.strip(_STRIP_CHARS)
        body = bare.lstrip("_")
        lead = len(bare) - len(body)
        trail = len(bare) - len(bare.rstrip("_"))
        if lead and lead == trail:  # _x_, __x__
            token = bare[lead:-trail]
        elif lead and body.startswith("*"):  # _**a.py** (x)_
            token = body
        else:
            return bare


def _extract_path_token(text: str) -> str | None:
    """Return *text*'s first whitespace-delimited token if it looks like a path.

    List/emphasis/table decoration is stripped first, so ``- `a/b.py` `` and
    ``- **a/b.py**`` both yield ``a/b.py``. ``_`` is stripped only as a matched
    pair around the token and never inside backticks (#4443), so ``_tasks.py``
    keeps its underscore and so does ``_a/b.py (new)_``.
    """
    token = text.strip().lstrip("* ").split(maxsplit=1)[0:1]
    if not token:
        return None
    candidate = _strip_decoration(token[0])
    return candidate if _looks_like_path(candidate) else None


def _strip_fenced_lines(lines: list[str]) -> list[str]:
    """Drop fenced code-block lines, and the fences delimiting them.

    Recognizes both ``` and ~~~ fence markers. A fence marker may be indented
    under a list item and still toggles correctly (matched via
    ``.strip().startswith(...)``). Either marker type toggles the same single
    ``in_fence`` flag — a stray ``~~~`` line inside a ``` block also toggles
    state; mismatched fence types are not tracked separately. A language tag
    (e.g. ```` ```python ````) still opens a fence. An unterminated fence
    swallows the rest of the document, which is the safe direction: a fenced
    illustration must never be read as plan structure.
    """
    kept: list[str] = []
    in_fence = False
    for line in lines:
        if line.strip().startswith(_FENCE_MARKERS):
            in_fence = not in_fence
        elif not in_fence:
            kept.append(line)
    return kept


# Tabs count as 4 columns when comparing bullet indentation (CommonMark).
_TAB_WIDTH = 4


def _indent_width(line: str) -> int:
    """Return *line*'s leading-whitespace width, tabs expanded to 4 columns."""
    expanded = line.expandtabs(_TAB_WIDTH)
    return len(expanded) - len(expanded.lstrip())


def _resolve_nested_path(
    token: str | None,
    indent: int,
    dir_ctx: tuple[int, str] | None,
) -> tuple[str | None, tuple[int, str] | None]:
    """Resolve one bullet's path token against the directory context (#2909).

    *dir_ctx* is ``(indent, "some/dir/")`` for the most recent directory
    bullet. A bullet at the same or lesser indent ends that context; a deeper
    bullet whose token has no ``/`` resolves to ``<dir>/<token>``. A token with
    its own ``/``, or any token with no directory context, stays as written.
    Returns ``(candidate, new dir_ctx)``.
    """
    if dir_ctx is not None and indent <= dir_ctx[0]:
        dir_ctx = None  # same-or-lesser indent: context over
    if token is None:
        return None, dir_ctx  # prose bullet: no path, context kept
    if token.endswith("/"):
        return token, (indent, token)  # directory bullet: new context
    if dir_ctx is not None and "/" not in token:
        return dir_ctx[1] + token, dir_ctx  # nested bare filename
    return token, dir_ctx  # own "/" or no context: as written


def _files_section_lines(plan_text: str) -> list[str]:
    """The fence-stripped body lines of the plan's files-modified section.

    The heading is matched by prefix (``_FILES_HEADING_PREFIX``); the body ends
    at the next heading shallower than ``####``. Empty when no heading matches.
    """
    lines = _strip_fenced_lines(plan_text.splitlines())
    try:
        start = next(
            i
            for i, line in enumerate(lines)
            if line.strip().startswith(_FILES_HEADING_PREFIX)
        )
    except StopIteration:
        return []
    body: list[str] = []
    for line in lines[start + 1 :]:
        stripped = line.strip()
        if stripped.startswith("#") and not stripped.startswith("####"):
            break  # next section — the Files Modified body has ended
        body.append(line)
    return body


def parse_plan_files_modified(plan_text: str) -> list[str]:
    """Extract the file paths listed under the plan's files-modified section.

    Parsing is fence-aware: lines inside a ``` or ~~~ code fence are removed
    first, so a plan that merely *illustrates* a ``## Files Modified`` section
    (heading or bullets) inside a fenced example cannot be mistaken for the
    real manifest.

    The heading is matched by prefix (``_FILES_HEADING_PREFIX``). Within the
    section body, paths may be carried either as bullets (``- path`` /
    ``* path``) or as the first cell of a markdown table row (``| path | ... |``)
    — both shapes occur in real plans (#1779, #1784). Returns them in document
    order, de-duplicated.

    A bare filename in a bullet nested under a directory bullet resolves
    against it (#2909): ``- some/dir/`` then ``  - tool_a.py`` yields
    ``some/dir/`` and ``some/dir/tool_a.py``. See :func:`_resolve_nested_path`.

    Returns an empty list when no matching heading is found. Unlike the gate
    script's caller (which treats that as a parse error), callers here treat an
    empty manifest as "no declared file scope" rather than hard-blocking a plan
    that predates the manifest convention.
    """
    paths: list[str] = []
    dir_ctx: tuple[int, str] | None = None
    for line in _files_section_lines(plan_text):
        stripped = line.strip()
        candidate: str | None
        if stripped.startswith(("- ", "* ")):
            candidate, dir_ctx = _resolve_nested_path(
                _extract_path_token(stripped[2:]), _indent_width(line), dir_ctx
            )
        elif stripped.startswith("|") and stripped.count("|") >= _MIN_TABLE_PIPES:
            cells = stripped.split("|")
            candidate = _extract_path_token(cells[1]) if len(cells) > 1 else None
            dir_ctx = None  # a table ends the list; rows never resolve
        else:
            continue
        if candidate and candidate not in paths:
            paths.append(candidate)
    return paths


def parse_plan_scope_tier(plan_text: str) -> ScopeTier | None:
    """Return the tier named by the plan's ``**Scope tier:**`` marker (#2767).

    Fence-aware like :func:`parse_plan_files_modified`: a marker inside a ```
    or ~~~ fence is an illustration and is skipped. The match is
    case-insensitive and the value is returned lowercase; anything after the
    value (a ``(N files, ~M lines, ...)`` measurement or a ``*(downgraded at
    Stage 3 ...)*`` note) is ignored. The first matching line wins. ``None``
    when no line carries a ``small`` or ``large`` marker.
    """
    for line in _strip_fenced_lines(plan_text.splitlines()):
        match = _SCOPE_TIER_MARKER.match(line)
        if match is not None:
            if match.group(1).lower() == SCOPE_TIER_LARGE:
                return SCOPE_TIER_LARGE
            return SCOPE_TIER_SMALL
    return None


# A bullet's trailing parenthesised tail, and the first signed ``~N`` in it.
_PAREN_TAIL = re.compile(r"\(([^()]*)\)\s*$")
_TILDE_NUMBER = re.compile(r"~\s*(-?[0-9]+)")


def parse_plan_lines_estimate(plan_text: str) -> int:
    """Sum the plan's per-file ``(~N lines)`` estimates (#3464).

    For every bullet of the files-modified section (the same fence-aware
    section :func:`parse_plan_files_modified` reads), the signed FIRST number
    after a ``~`` in the bullet's trailing parenthesised tail is added:
    ``(~140 lines)`` contributes 140, and ``(~-230 lines net, plus ~120
    added)`` contributes -230 (the trailing "plus" clause is ignored). A bullet
    with no tail, or with no ``~N`` in it, contributes 0. Table rows are not
    read. ``0`` when the section is absent.
    """
    total = 0
    for line in _files_section_lines(plan_text):
        stripped = line.strip()
        if not stripped.startswith(("- ", "* ")):
            continue
        tail = _PAREN_TAIL.search(stripped)
        number = _TILDE_NUMBER.search(tail.group(1)) if tail is not None else None
        if number is not None:
            total += int(number.group(1))
    return total


def resolve_review_scope_tier(
    plan_text: str | None,
    scope_hint: str | None,
    measured: tuple[int, int] | None,
) -> ScopeTier | None:
    """Resolve a review sentinel's tier in the Claude review's order (#2767).

    1. The plan's ``**Scope tier:**`` marker (skipped when *plan_text* is
       ``None``, i.e. no ``.cw/plan.md``).
    2. *scope_hint*, only when it is exactly ``small`` or ``large``.
    3. *measured* ``(files, lines)`` diff stat: small iff files <=
       :data:`SMALL_TIER_MAX_FILES` and lines <= :data:`SMALL_TIER_MAX_LINES`
       (the pre-v4 rule, kept for callers that resolve without the plan
       marker; see the note on those constants and #2846).

    ``None`` when every source is absent; the ship-path caller blocks on that
    rather than defaulting to small. The Claude review's Step 1.5 (an agent's
    forbidden-area downgrade) and its "no forbidden-area touches" clause in the
    diff-stat rule have no equivalent here: forbidden-area touches cannot be
    seen from Python, so the diff stat is judged on its numbers alone.
    """
    if plan_text is not None:
        marker = parse_plan_scope_tier(plan_text)
        if marker is not None:
            return marker
    if scope_hint == SCOPE_TIER_LARGE:
        return SCOPE_TIER_LARGE
    if scope_hint == SCOPE_TIER_SMALL:
        return SCOPE_TIER_SMALL
    if measured is None:
        return None
    if not is_large_diff(*measured):
        return SCOPE_TIER_SMALL
    return SCOPE_TIER_LARGE
