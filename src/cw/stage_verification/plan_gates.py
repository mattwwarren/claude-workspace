"""Gate set B: cw's cross-checks of a PLAN turn's plan text and sentinel (#3060 R6).

Each gate is a pure function returning a :class:`GateFailure` or ``None``. The
model classifies the scope tier; cw only cross-checks it (exactly one
``**Scope tier:**`` line, and the sentinel's tier must match it). No tier is
ever computed here from a file or line count. TMPDIR scrubbing does not apply:
these are in-process Python checks with no spawned child to scrub.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from cw.auto_dev_result import SCOPE_TIER_LARGE, SCOPE_TIER_SMALL
from cw.plan_files import (
    _FENCE_MARKERS,
    _FILES_HEADING_PREFIX,
    _SCOPE_TIER_MARKER,
    _strip_fenced_lines,
    parse_plan_files_modified,
    parse_plan_scope_tier,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.auto_dev_result import AutoDevResult
    from cw.models import TicketTask

# PLAN status vocabulary the gate transitions read. Defined here, below the codex
# package, so ``cw.codex_plan._result`` imports them back (#3710).
PLAN_STAGE_COMPLETE: Final = "stage_complete"
PLAN_PENDING_APPROVAL: Final = "plan_pending_approval"
PLAN_APPROVAL_NEXT_ACTIONS: Final = ("user_decide_plan_approval",)

#: The plan text cw would write is missing or empty.
CODEX_PLAN_ARTIFACT_MISSING: Final = "codex_plan_artifact_missing"
#: A gate-set-B structural check refused the plan; ``details`` names the gate.
CODEX_PLAN_GATE_FAILED: Final = "codex_plan_gate_failed"

#: The ``next_actions`` a large plan parked for row approval carries.
APPROVAL_NEXT_ACTIONS: Final = PLAN_APPROVAL_NEXT_ACTIONS


@dataclass(frozen=True)
class GateFailure:
    """One refused gate: the blocked reason and the details naming the gate."""

    reason: str
    details: str


@dataclass(frozen=True)
class ApprovalCheck:
    """The result after the large-tier approval gate, and any re-park note."""

    result: AutoDevResult
    mismatch: tuple[str, str] | None = None


def check_artifact(plan_text: str) -> GateFailure | None:
    """The plan text must be non-empty."""
    if plan_text.strip():
        return None
    return GateFailure(
        CODEX_PLAN_ARTIFACT_MISSING, "the PLAN turn returned an empty plan_markdown"
    )


def check_plan_files(plan_text: str) -> GateFailure | None:
    """The plan must carry a ``## Files Modified`` section with at least one path."""
    if parse_plan_files_modified(plan_text):
        return None
    return GateFailure(
        CODEX_PLAN_GATE_FAILED,
        "gate files_modified: no ## Files Modified section with a file path",
    )


def _tier_line_count(plan_text: str) -> int:
    """How many fence-aware ``**Scope tier:**`` lines the plan carries."""
    return sum(
        1
        for line in _strip_fenced_lines(plan_text.splitlines())
        if _SCOPE_TIER_MARKER.match(line) is not None
    )


def check_scope_tier(plan_text: str, sentinel_tier: str | None) -> GateFailure | None:
    """Exactly one tier line, and the sentinel's ``scope.tier`` must equal it."""
    count = _tier_line_count(plan_text)
    if count != 1:
        return GateFailure(
            CODEX_PLAN_GATE_FAILED,
            f"gate scope_tier_line: expected exactly one **Scope tier:** line, "
            f"found {count}",
        )
    plan_tier = parse_plan_scope_tier(plan_text)
    if plan_tier != sentinel_tier:
        return GateFailure(
            CODEX_PLAN_GATE_FAILED,
            f"gate scope_tier_match: the plan says {plan_tier!r} but the "
            f"sentinel says {sentinel_tier!r}",
        )
    return None


#: The three gates a codex PLAN format re-emit may repair (#4247). Only these
#: formatting defects are eligible; every other failure keeps its block.
SCOPE_TIER_LINE_GATE: Final = "scope_tier_line"
FILES_MODIFIED_HEADING_GATE: Final = "files_modified_heading"
WORKING_PLAN_HEADING_GATE: Final = "working_plan_heading"
MECHANICAL_FORMAT_GATES: Final[tuple[str, ...]] = (
    SCOPE_TIER_LINE_GATE,
    FILES_MODIFIED_HEADING_GATE,
    WORKING_PLAN_HEADING_GATE,
)
_FILES_MODIFIED_HEADING: Final = "## Files Modified"

# A line declaring a tier value after a colon, any word. A value other than the
# sentinel's (``medium`` included) is a disagreement, not a format defect.
_TIER_CLAIM: Final = re.compile(
    r"^[\s>#*_`-]*scope[\s-]tier[\s*_`]*:[\s*_`]*([a-z]+)",
    re.IGNORECASE,
)
# The looser forms ``_names_other_tier`` reads, on a line with its markdown
# removed. Intra-word underscores (``large_diff``) stay.
_EMPHASIS: Final = re.compile(r"[*`]+|(?<!\w)_+|_+(?!\w)")
_DECORATION: Final = re.compile(r"^(?:[\s>#|+-]|\d+[.)]|\[[ xX]?\])*")
_TIER_MENTION: Final = re.compile(r"scope[\s_-]*tier", re.IGNORECASE)
_TIER_LABEL: Final = re.compile(
    r"^(?:tier|scope)\s*(?:[:|=\N{EN DASH}\N{EM DASH}]|-\s)", re.IGNORECASE
)
_TIER_HEADING: Final = re.compile(r"^(?:tier|scope)\s*[:|]?\s*$", re.IGNORECASE)
# Blank lines, table separators and setext underlines.
_RULE_LINE: Final = re.compile(r"^[\s|:=-]*$")
# A line that is only a tier declaration, with an optional parenthetical note.
# These are the only lines a tier re-emit may touch.
_TIER_ONLY_LINE: Final = re.compile(
    r"^[\s#*_`-]*scope[\s-]tier[\s*_`]*:?[\s*_`]*(?:small|large)[\s*_`.]*"
    r"(?P<note>\([^()]*\))?[\s*_.]*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FormatDefects:
    """The mechanical defects a re-emit is asked to fix, and the fixes they need.

    ``heading_fixes`` pairs each misformatted line (stripped, as written) with its
    canonical heading. ``tier`` is the sentinel tier the tier line must carry.
    """

    gates: tuple[str, ...]
    heading_fixes: tuple[tuple[str, str], ...] = ()
    tier: str | None = None


def _fence_flags(lines: Sequence[str]) -> list[bool]:
    """True for each line inside a fence and for the fence markers (the same toggle
    rule as :func:`cw.plan_files._strip_fenced_lines`)."""
    flags: list[bool] = []
    in_fence = False
    for line in lines:
        if line.strip().startswith(_FENCE_MARKERS):
            in_fence = not in_fence
            flags.append(True)
        else:
            flags.append(in_fence)
    return flags


def _plain_lines(text: str) -> list[str]:
    lines = text.splitlines()
    return [
        line
        for line, fenced in zip(lines, _fence_flags(lines), strict=True)
        if not fenced
    ]


def _heading_title(line: str) -> str:
    """A heading line's title, ignoring level, bold markers and a trailing colon."""
    return line.strip().lstrip("#*_ ").rstrip("*_: ").casefold()


def heading_format_fixes(
    text: str, headings: Sequence[str]
) -> tuple[tuple[str, str], ...]:
    """A fix for each canonical heading that is absent but has exactly one
    misformatted line (non-fenced, starting ``#`` or ``**``) with its title."""
    plain = _plain_lines(text)
    present = {line.rstrip() for line in plain}
    fixes: list[tuple[str, str]] = []
    for heading in headings:
        if heading in present:
            continue
        title = _heading_title(heading)
        matches = [
            line
            for line in plain
            if line.strip().startswith(("#", "**")) and _heading_title(line) == title
        ]
        if len(matches) == 1:
            fixes.append((matches[0].strip(), heading))
    return tuple(fixes)


def apply_heading_fixes(text: str, fixes: Sequence[tuple[str, str]]) -> str:
    """Replace each non-fenced line named by *fixes* with its canonical heading."""
    if not fixes:
        return text
    table = dict(fixes)
    lines = text.splitlines(keepends=True)
    flags = _fence_flags([line.rstrip("\r\n") for line in lines])
    out: list[str] = []
    for line, fenced in zip(lines, flags, strict=True):
        key = line.strip()
        if fenced or key not in table:
            out.append(line)
            continue
        body = line.rstrip("\r\n")
        out.append(table[key] + line[len(body) :])
    return "".join(out)


def _tier_claims(plan_text: str) -> list[str]:
    """The tier value each non-fenced tier-claim line declares, lowercased."""
    values: list[str] = []
    for line in _plain_lines(plan_text):
        match = _TIER_CLAIM.match(line)
        if match is not None:
            values.append(match.group(1).lower())
    return values


def _names_other_tier(plan_text: str, sentinel_tier: str) -> bool:
    """True when the plan may declare the tier the sentinel does not, in any form.

    Deliberately broad: a line that mentions the scope tier or opens with a
    ``Tier:`` or ``Scope:`` label and names the other tier, or a tier heading
    followed by it. A false positive only keeps the block.
    """
    other = SCOPE_TIER_SMALL if sentinel_tier == SCOPE_TIER_LARGE else SCOPE_TIER_LARGE
    names = re.compile(rf"\b{other}\b", re.IGNORECASE)
    after_heading = False
    for raw in _plain_lines(plan_text):
        if _RULE_LINE.match(raw):
            continue
        line = _DECORATION.sub("", _EMPHASIS.sub("", raw)).strip()
        if after_heading and names.match(line):
            return True
        mention = _TIER_MENTION.search(line) is not None
        if (mention or _TIER_LABEL.match(line)) and names.search(line):
            return True
        after_heading = mention or _TIER_HEADING.match(line) is not None
    return False


def _tier_disagrees(plan_text: str, sentinel_tier: str) -> bool:
    """True when the plan disagrees with the sentinel's tier: a tier-claim line
    declares another value, or a looser form may name the other tier.

    The one definition of disagreement every re-emit path reads.
    """
    if any(value != sentinel_tier for value in _tier_claims(plan_text)):
        return True
    return _names_other_tier(plan_text, sentinel_tier)


def _one_tier_line_reachable(plan_text: str) -> bool:
    """False when no reply :func:`reemit_rejection` accepts can carry exactly one
    counted tier line.

    A counted line with extra text must be kept. A parenthetical found only on
    counted tier-only lines needs the one counted line to carry it.
    """
    needed = 0
    counted_notes: set[str] = set()
    uncounted_notes: set[str] = set()
    for line in _plain_lines(plan_text):
        counted = _SCOPE_TIER_MARKER.match(line) is not None
        tier_only = _TIER_ONLY_LINE.match(line)
        if tier_only is None:
            needed += counted
            continue
        note = tier_only.group("note")
        if note is not None:
            (counted_notes if counted else uncounted_notes).add(note)
    return needed + len(counted_notes - uncounted_notes) <= 1


def tier_line_repairable(plan_text: str, sentinel_tier: str | None) -> bool:
    """True when the tier-line count is the only defect and a re-emit can fix it:
    the count is not 1, the sentinel names a tier, nothing may disagree with it,
    and an accepted reply with one counted line exists."""
    if sentinel_tier is None or _tier_line_count(plan_text) == 1:
        return False
    if _tier_disagrees(plan_text, sentinel_tier):
        return False
    return _one_tier_line_reachable(plan_text)


def _files_heading_fixes(plan_text: str) -> tuple[tuple[str, str], ...] | None:
    """The one fix for a misformatted Files Modified heading, or ``None`` when the
    section is missing, a ``## Files`` heading already exists, or the fix would
    still leave no path."""
    if any(
        line.strip().startswith(_FILES_HEADING_PREFIX)
        for line in _plain_lines(plan_text)
    ):
        return None
    fixes = heading_format_fixes(plan_text, (_FILES_MODIFIED_HEADING,))
    if not fixes:
        return None
    if check_plan_files(apply_heading_fixes(plan_text, fixes)) is not None:
        return None
    return fixes


def mechanical_gate_defects(
    plan_text: str, sentinel_tier: str | None
) -> FormatDefects | None:
    """The named mechanical defects of *plan_text*, or ``None`` when the plan is
    eligible for no re-emit.

    ``None`` covers a passing plan, and any failure outside the named list: an
    empty plan, a missing or path-less Files section, a tier disagreement, or a
    tier count with no sentinel tier. One such failure disqualifies the rest.
    """
    if check_artifact(plan_text) is not None:
        return None
    # Checked whichever gate failed: a canonical line that passes the count can
    # sit beside a plain line declaring the other tier.
    if sentinel_tier is not None and _tier_disagrees(plan_text, sentinel_tier):
        return None
    gates: list[str] = []
    tier: str | None = None
    if check_scope_tier(plan_text, sentinel_tier) is not None:
        if not tier_line_repairable(plan_text, sentinel_tier):
            return None
        gates.append(SCOPE_TIER_LINE_GATE)
        tier = sentinel_tier
    heading_fixes: tuple[tuple[str, str], ...] = ()
    if check_plan_files(plan_text) is not None:
        files_fixes = _files_heading_fixes(plan_text)
        if files_fixes is None:
            return None
        gates.append(FILES_MODIFIED_HEADING_GATE)
        heading_fixes = files_fixes
    if not gates:
        return None
    return FormatDefects(gates=tuple(gates), heading_fixes=heading_fixes, tier=tier)


def _kept_lines(text: str, *, drop_tier: bool) -> list[str]:
    """The lines a re-emit must preserve: fenced lines verbatim, and the rest with
    blanks dropped and trailing space trimmed. Tier-only lines go when *drop_tier*."""
    lines = text.splitlines()
    kept: list[str] = []
    for line, fenced in zip(lines, _fence_flags(lines), strict=True):
        if fenced:
            kept.append(line)
            continue
        if not line.strip():
            continue
        if drop_tier and _TIER_ONLY_LINE.match(line) is not None:
            continue
        kept.append(line.rstrip())
    return kept


def _tier_only_lines(text: str) -> list[str]:
    return [line.strip() for line in _plain_lines(text) if _TIER_ONLY_LINE.match(line)]


def _tier_note(line: str) -> str | None:
    match = _TIER_ONLY_LINE.match(line)
    return match.group("note") if match is not None else None


def reemit_rejection(
    original: str, reemitted: str, defects: FormatDefects
) -> str | None:
    """Why *reemitted* is not an acceptable re-emit of *original*; ``None`` if it is.

    Every line outside fences must match, after the named heading fixes are
    applied to the original and any tier-only lines are set aside. For a tier
    defect, each tier-only line the re-emit writes must be an original line, the
    canonical line, or the canonical line with an original note, and every
    original note must survive on a tier-only line.
    """
    drop_tier = SCOPE_TIER_LINE_GATE in defects.gates
    fixed = apply_heading_fixes(original, defects.heading_fixes)
    if _kept_lines(fixed, drop_tier=drop_tier) != _kept_lines(
        reemitted, drop_tier=drop_tier
    ):
        return "the re-emit changed the plan's content"
    if not drop_tier:
        return None
    canonical = f"**Scope tier:** {defects.tier}"
    original_tier = _tier_only_lines(original)
    notes: set[str] = set()
    for line in original_tier:
        note = _tier_note(line)
        if note is not None:
            notes.add(note)
    reemit_tier = _tier_only_lines(reemitted)
    for line in reemit_tier:
        if line in original_tier or line == canonical:
            continue
        if any(line == f"{canonical} {note}" for note in notes):
            continue
        return "the re-emit wrote a different scope tier line"
    for note in notes:
        if not any(_tier_note(line) == note for line in reemit_tier):
            return "the re-emit dropped a scope tier note"
    return None


def has_approval_evidence(task: TicketTask) -> bool:
    """True when the row carries a row-path approval (``cw dev-queue approve``)."""
    return task.plan_approved_at is not None and bool(task.plan_approved_fingerprint)


@dataclass(frozen=True)
class CommentApproval:
    """A comment-path approval and the plan fingerprints it was compared on (#3465).

    ``parked`` is the fingerprint the previous park persisted; ``current`` is the
    fingerprint of the plan being gated. The comment approves only when they match.
    """

    comment_id: str
    parked: str
    current: str


def _with_friction(result: AutoDevResult, friction: str) -> AutoDevResult:
    return result.model_copy(
        update={"friction_highlights": [*result.friction_highlights, friction]}
    )


def check_large_tier_approval(
    result: AutoDevResult,
    task: TicketTask,
    plan_fingerprint: str,
    *,
    alternate: bool = False,
    comment: CommentApproval | None = None,
) -> ApprovalCheck:
    """A large ``stage_complete`` needs approval evidence bound to this plan.

    Order: a comment approval whose parked and current fingerprints match
    approves; a comment whose fingerprints differ is consumed (friction note,
    no fast path). Then row evidence is required, and equal fingerprints or the
    operator-authority *alternate* approve. Otherwise the result re-parks, with
    a mismatch tuple when row evidence exists. With no keywords the check is
    the row-only rule it always was.
    """
    if result.status != PLAN_STAGE_COMPLETE or result.scope.tier != SCOPE_TIER_LARGE:
        return ApprovalCheck(result)
    if comment is not None and comment.parked == comment.current:
        return ApprovalCheck(result)
    consumed: str | None = None
    if comment is not None:
        consumed = (
            f"plan_comment_approval_consumed: comment={comment.comment_id} "
            f"parked={comment.parked} current={comment.current}"
        )
    parked = result.model_copy(
        update={
            "status": PLAN_PENDING_APPROVAL,
            "next_actions": list(APPROVAL_NEXT_ACTIONS),
        }
    )
    if consumed is not None:
        parked = _with_friction(parked, consumed)
    if not has_approval_evidence(task):
        return ApprovalCheck(parked)
    approved = task.plan_approved_fingerprint or ""
    if approved == plan_fingerprint or alternate:
        return ApprovalCheck(
            result if consumed is None else _with_friction(result, consumed)
        )
    friction = (
        f"plan_approval_fingerprint_mismatch: approved={approved} "
        f"current={plan_fingerprint}"
    )
    parked = _with_friction(parked, friction)
    return ApprovalCheck(parked, mismatch=(approved, plan_fingerprint))
