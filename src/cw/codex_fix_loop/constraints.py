"""Binding operator constraints for the codex fix loop (#2633).

The fix prompt used to carry only the ticket text, the plan, the scope rules
and the fence, so a fix cycle could re-add a mechanism the operator had ruled
out in the ``auto-dev-preflight-resolutions`` comment. This module is pure:
the driver fetches the ticket's comments once per run and hands them here.

Provenance: the trust evaluator (:mod:`cw.ticket_snapshot._binding`) decides which
comments may constrain, by one author rule on every tracker; this module reads no
login and no operator id. The newest qualifying comment wins. The driver picks
twice, once claim-blind and once without the ids a session reported posting, and
:func:`merge_comment_constraints` joins the picks, so a claimed comment never
removes a prohibition of an older one. A ticket body whose resolutions section
binds defers to the ticket text the prompt already inlines.

The row is a second, additive source (#2964): every ``cw review constrain``
entry on the dev-queue row is parsed with the same rules (flagged
``from_row``) and merged after the comment's by :func:`with_row_constraints`.
Its authority is where the command ran, so it applies on every tracker. Row
entries are append-only and
cannot be superseded yet (retraction is tracked in #2968); the breach label
and recovery hint say which source a violated rule came from.

:func:`extract_forbidden` is deterministic and pinned: only a sentence matching
:data:`_PROHIBITION` contributes, its backticked identifier-, dotted- or
path-shaped spans become forbidden tokens, and the whole word ``lock`` or an
explicit state-file phrase forbids that detector kind. A token or kind only
triggers when the cycle INTRODUCES it (a new file at that path, or an added
line naming a token absent from that file at the cycle's base, or a net-new
detector hit), so a cycle that merely edits something the file already holds
is never parked. Only non-test source files are checked: a cycle that
mentions a forbidden token in documentation or prose is never parked. The rest
of the comment is advisory prompt text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, NamedTuple

from cw._git import git_output
from cw.codex_review import (
    CODEX_FIX_CONSTRAINT_VIOLATION,
    CODEX_FIX_LOOP_GROWTH_GUARD_KEY,
    _parse_unified_diff,
)
from cw.gh.issues import RESOLUTIONS_MARKER
from cw.models.operator_constraint import (
    OPERATOR_CONSTRAIN_COMMAND,
    render_constraint_entries,
    render_decided_entries,
    split_constraints,
)
from cw.stage_verification.baseline import cycle_diff
from cw.stage_verification.fence import (
    LEFT_STAGED_HINT,
    SETTLE_FINDING_HINT,
    FenceBreach,
)
from cw.stage_verification.growth import AdditionKind, detect_additions, is_source_path
from cw.stage_verification.posted_text import (
    POSTED_TEXT_MAX_CHARS,
    describe_added_line,
    redact_and_cap,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

    from cw.models.operator_constraint import OperatorConstraint
    from cw.stage_verification.baseline import CycleBaseline

SECTION_HEADING = "## Binding Operator Constraints"
SECTION_MAX_CHARS = 8000
_SECTION_TRUNCATED = "\n\n[truncated: read the full operator comment on the ticket]"
# A sentence ends at `.`, `!` or `?` followed by whitespace, or at a newline.
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n")
# The apostrophe in "don't" may be straight or curly (U+2019).
_PROHIBITION = re.compile(
    r"\b(?:(?:do not|don['\N{RIGHT SINGLE QUOTATION MARK}]t)\s+"
    r"(?:add|introduce|create|re-add|build)"
    r"|(?:must not|never)\s+(?:add|introduce|create)|no new)\b",
    re.IGNORECASE,
)
_BACKTICKED = re.compile(r"`([^`\n]+)`")
# Words after which a backticked span is something the operator approved or
# told the implementer to reuse (#3204). Bare `use` is excluded ("no new use
# of `x`" is a prohibition); `use`/`using` count only right before a span.
_ALLOW_WORDS = (
    r"\b(?:re-?use|reusing|keep|keeping|approved|allowed)\b"
    r"|\b(?:use|using)\s+(?=`)"
)
# A backticked span is consumed whole, so `;`, `:` or a word inside it never
# ends a clause. A colon ends one only after a span has been named (#3204).
_CLAUSE_SCAN = re.compile(
    rf"(?P<span>`[^`\n]*`)|(?P<end>;|{_ALLOW_WORDS})|(?P<colon>:)", re.IGNORECASE
)
# Stripped from both ends of a backticked span, after surrounding whitespace.
_SPAN_EDGE_CHARS = ".,:;!?'\"()[]{}"
_TOKEN_SHAPE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:[./-][A-Za-z0-9_]+)*")
_MIN_TOKEN_CHARS = 4
_LOCK_WORD = re.compile(r"\block\b", re.IGNORECASE)
_STATE_PHRASE = re.compile(
    r"\b(?:state[- ]file|on-disk (?:state )?file|sidecar)\b", re.IGNORECASE
)
_CONSTRAINT_SENTENCE_MAX_CHARS = 200


class ConstraintRule(NamedTuple):
    """One prohibition sentence and what it forbids.

    ``from_row`` marks a rule parsed from a ``cw review constrain`` entry on
    the dev-queue row (#2964) rather than from the resolutions comment; it
    picks the breach label and recovery hint. ``dated`` and ``author`` name the
    comment a comment rule came from (#4653).
    """

    sentence: str
    tokens: frozenset[str]
    kinds: frozenset[AdditionKind]
    from_row: bool = False
    dated: str | None = None
    author: str | None = None


@dataclass(frozen=True)
class OperatorConstraints:
    """The operator's binding constraints and what they forbid.

    ``body``/``author``/``created_at``/``comment_id`` describe the selected
    resolutions comment; with no comment (row-only) they are ``""``, ``""``,
    ``None`` and ``None``. ``row_body`` is the rendered operator row entries
    (#2964), or ``""`` when the row has none. ``rules`` holds the comment's
    rules followed by the operator row entries'. ``decided_body`` (#2984) is
    the rendered plan-derived row entries: prompt text only, never a rule.
    ``extra_bodies`` (#4653) holds the bodies of further binding comments, whose
    rules are in ``rules`` too.
    """

    body: str
    author: str
    created_at: str | None
    comment_id: str | None
    rules: tuple[ConstraintRule, ...]
    row_body: str = ""
    decided_body: str = ""
    extra_bodies: tuple[str, ...] = ()

    @property
    def forbidden_tokens(self) -> frozenset[str]:
        """Every forbidden token across the prohibition sentences."""
        return frozenset(t for rule in self.rules for t in rule.tokens)

    @property
    def forbidden_kinds(self) -> frozenset[AdditionKind]:
        """Every forbidden detector kind across the prohibition sentences."""
        return frozenset(k for rule in self.rules for k in rule.kinds)


def _author_login(comment: dict[str, object]) -> str | None:
    author = comment.get("author")
    login = author.get("login") if isinstance(author, dict) else None
    return login if isinstance(login, str) else None


def select_constraint_comment(
    comments: Iterable[dict[str, object]], *, ticket_text: str | None
) -> dict[str, object] | None:
    """Return the newest of *comments*, or ``None``.

    *comments* already passed the trust evaluator, oldest first, so the newest is
    the last one, never a string ``max`` over ``createdAt``. ``None`` when there
    is none, or when *ticket_text* carries the marker: pass it only when the
    ticket body binds, whose section the prompt inlines as ``## Ticket Context``.
    """
    if ticket_text and RESOLUTIONS_MARKER in ticket_text:
        return None
    return next(reversed(list(comments)), None)


def _clean_token(span: str) -> str | None:
    token = span.strip().strip(_SPAN_EDGE_CHARS)
    if len(token) < _MIN_TOKEN_CHARS or not _TOKEN_SHAPE.fullmatch(token):
        return None
    return token


def _sentence_kinds(sentence: str) -> frozenset[AdditionKind]:
    kinds: set[AdditionKind] = set()
    if _LOCK_WORD.search(sentence):
        kinds.add(AdditionKind.LOCK)
    if _STATE_PHRASE.search(sentence):
        kinds.add(AdditionKind.STATE_FILE)
    return frozenset(kinds)


def _clause_end(sentence: str, start: int) -> int:
    """Return where the prohibition clause that begins at *start* ends (#3204).

    Scans the whole sentence so backtick pairing always starts at the sentence
    start. A ``;``, an allow word, or a colon after an already-named span ends
    the clause; a bare colon before any span does not. Spans are consumed whole.
    """
    named = False
    for hit in _CLAUSE_SCAN.finditer(sentence):
        if hit.start() < start:
            continue
        if hit.lastgroup == "span":
            named = True
        elif hit.lastgroup == "end" or (hit.lastgroup == "colon" and named):
            return hit.start()
    return len(sentence)


def _prohibited_spans(sentence: str) -> list[str]:
    """Return the backticked spans inside a prohibition clause of *sentence*.

    Each prohibition phrase gets its own region, starting at the phrase's end;
    spans before the verb, or after the region's cut, are not forbidden.
    """
    spans: list[str] = []
    for match in _PROHIBITION.finditer(sentence):
        region_end = _clause_end(sentence, match.end())
        spans.extend(
            span.group(1)
            for span in _BACKTICKED.finditer(sentence)
            if span.start() >= match.end() and span.end() <= region_end
        )
    return spans


def constraint_rules(
    body: str, *, from_row: bool = False
) -> tuple[ConstraintRule, ...]:
    """Return one rule per prohibition sentence of *body* (#2633, #3204).

    Tokens come only from the clause after each prohibition phrase, up to the
    first ``;``, allow word, or colon-after-a-named-span. Kinds stay whole-sentence.
    """
    rules: list[ConstraintRule] = []
    for sentence in _SENTENCE_SPLIT.split(body):
        if not _PROHIBITION.search(sentence):
            continue
        cleaned = (_clean_token(span) for span in _prohibited_spans(sentence))
        tokens = frozenset(token for token in cleaned if token is not None)
        rules.append(
            ConstraintRule(
                sentence.strip(), tokens, _sentence_kinds(sentence), from_row
            )
        )
    return tuple(rules)


def extract_forbidden(
    body: str,
) -> tuple[frozenset[str], frozenset[AdditionKind]]:
    """Return the forbidden tokens and detector kinds *body* names."""
    rules = constraint_rules(body)
    tokens = frozenset(t for rule in rules for t in rule.tokens)
    kinds = frozenset(k for rule in rules for k in rule.kinds)
    return tokens, kinds


def constraints_from_comment(comment: dict[str, object]) -> OperatorConstraints:
    """Build the constraints a selected comment carries."""
    body = comment.get("body")
    text = body if isinstance(body, str) else ""
    comment_id = comment.get("id")
    created = comment.get("createdAt")
    created_at = created if isinstance(created, str) and created else None
    author = _author_login(comment)
    return OperatorConstraints(
        body=text,
        author=author or "",
        created_at=created_at,
        comment_id=comment_id if isinstance(comment_id, str) else None,
        rules=tuple(
            rule._replace(dated=created_at, author=author)
            for rule in constraint_rules(text)
        ),
    )


def merge_comment_constraints(
    picks: Iterable[dict[str, object] | None],
) -> OperatorConstraints | None:
    """Join the picked comments into one set of constraints, or ``None`` (#4653).

    A missing pick and a repeat of the same comment id are dropped. The first
    remaining pick supplies the comment fields, the others ``extra_bodies``; a
    sentence two comments share gives one rule, the first pick's.
    """
    distinct: dict[object, OperatorConstraints] = {}
    for pick in picks:
        if pick is not None:
            distinct.setdefault(pick.get("id"), constraints_from_comment(pick))
    if not distinct:
        return None
    first, *others = distinct.values()
    rules: dict[str, ConstraintRule] = {}
    for rule in (rule for found in (first, *others) for rule in found.rules):
        rules.setdefault(rule.sentence, rule)
    return replace(
        first,
        rules=tuple(rules.values()),
        extra_bodies=tuple(other.body for other in others),
    )


def with_row_constraints(
    comment: OperatorConstraints | None, entries: Sequence[OperatorConstraint]
) -> OperatorConstraints | None:
    """Merge the row's ``cw review constrain`` *entries* into *comment* (#2964).

    Additive, never shadowing: the comment's fields and rules are kept and the
    operator entries' rules (``from_row=True``) follow them. Plan-derived
    entries (#2984) land in ``decided_body`` only and never become a rule, so
    an auto-derived entry with no retraction path cannot hard-park the loop.
    With no entries *comment* is returned unchanged; with no comment the
    result is row-only.
    """
    if not entries:
        return comment
    operator, plan = split_constraints(entries)
    row_rules = tuple(
        rule
        for entry in operator
        for rule in constraint_rules(entry.text, from_row=True)
    )
    row_body = render_constraint_entries(operator)
    decided_body = render_decided_entries(plan)
    if comment is None:
        return OperatorConstraints(
            body="",
            author="",
            created_at=None,
            comment_id=None,
            rules=row_rules,
            row_body=row_body,
            decided_body=decided_body,
        )
    return replace(
        comment,
        rules=comment.rules + row_rules,
        row_body=row_body,
        decided_body=decided_body,
    )


def _comment_block(body: str) -> str:
    text = "\n".join(
        line for line in body.splitlines() if RESOLUTIONS_MARKER not in line
    ).strip()
    if len(text) > SECTION_MAX_CHARS:
        text = text[:SECTION_MAX_CHARS] + _SECTION_TRUNCATED
    return (
        "The pre-flight resolutions comment on this ticket is binding. Do not "
        "introduce anything it rules out, even when a finding suggests it:\n\n"
        f"{text}"
    )


def _row_block(row_body: str) -> str:
    # Never truncated: `cw review constrain` caps the row at record time.
    return (
        "The operator's constraints recorded on this ticket's cw row with "
        f"`{OPERATOR_CONSTRAIN_COMMAND}` are binding. Do not introduce "
        "anything they rule "
        f"out, even when a finding suggests it:\n\n{row_body}"
    )


def _decided_block(decided_body: str) -> str:
    # Never truncated: the recorder caps plan-derived entries at record time.
    return (
        "The approved plan recorded these choices on purpose. Do not build code"
        " that reverses or works around them, even when a finding asks you to;"
        f" leave such a finding alone:\n\n{decided_body}"
    )


def render_section(constraints: OperatorConstraints | None) -> str | None:
    """Render the fix-prompt section for *constraints*, or ``None`` without any.

    A comment block appears for each selected comment, each capped on its own,
    the row block only when the row has operator entries, and the decided block
    (#2984) only when it has plan-derived ones, in that order.
    """
    if constraints is None:
        return None
    blocks: list[str] = []
    if constraints.body:
        blocks.append(_comment_block(constraints.body))
    blocks.extend(_comment_block(body) for body in constraints.extra_bodies)
    if constraints.row_body:
        blocks.append(_row_block(constraints.row_body))
    if constraints.decided_body:
        blocks.append(_decided_block(constraints.decided_body))
    return f"{SECTION_HEADING}\n" + "\n\n".join(blocks)


class ConstraintViolation(NamedTuple):
    """One thing a cycle introduced that a rule forbids (``line`` None: new file)."""

    path: str
    line: int | None
    label: str
    text: str
    rule: ConstraintRule


def _word(token: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])")


def _rule_for(rules: tuple[ConstraintRule, ...], label: str) -> ConstraintRule:
    return next(r for r in rules if label in r.tokens or label in r.kinds)


def _new_files(worktree: Path, baseline: CycleBaseline) -> frozenset[str]:
    out = git_output(
        [
            "diff",
            "--cached",
            "--diff-filter=A",
            "--name-only",
            "--no-renames",
            baseline.tree_sha,
        ],
        cwd=worktree,
    )
    return frozenset(line for line in out.splitlines() if line)


def _base_content(
    worktree: Path, baseline: CycleBaseline, path: str, new_files: frozenset[str]
) -> str:
    if path in new_files:
        return ""
    return git_output(["show", f"{baseline.tree_sha}:{path}"], cwd=worktree)


def _path_violations(
    constraints: OperatorConstraints, new_files: frozenset[str]
) -> list[ConstraintViolation]:
    return [
        ConstraintViolation(path, None, token, "", _rule_for(constraints.rules, token))
        for path in sorted(new_files)
        if is_source_path(path)
        for token in sorted(constraints.forbidden_tokens)
        if path == token or path.endswith(f"/{token}")
    ]


def _token_violations(
    worktree: Path,
    baseline: CycleBaseline,
    constraints: OperatorConstraints,
    added: dict[str, dict[int, str]],
    new_files: frozenset[str],
) -> list[ConstraintViolation]:
    found: list[ConstraintViolation] = []
    patterns = {t: _word(t) for t in sorted(constraints.forbidden_tokens)}
    for path, lines in sorted(added.items()):
        if not is_source_path(path):
            continue
        hits = [
            (n, text, token)
            for n, text in sorted(lines.items())
            for token, pattern in patterns.items()
            if pattern.search(text)
        ]
        if not hits:
            continue
        base = _base_content(worktree, baseline, path, new_files)
        found.extend(
            ConstraintViolation(
                path, n, token, text, _rule_for(constraints.rules, token)
            )
            for n, text, token in hits
            if not patterns[token].search(base)
        )
    return found


def find_violations(
    worktree: Path, baseline: CycleBaseline, constraints: OperatorConstraints
) -> list[ConstraintViolation]:
    """Return what the cycle's staged diff introduces that *constraints* forbid."""
    file_diffs, added, _window, _changed = _parse_unified_diff(
        cycle_diff(worktree, baseline)
    )
    new_files = _new_files(worktree, baseline)
    found = _path_violations(constraints, new_files)
    found += _token_violations(worktree, baseline, constraints, added, new_files)
    found += [
        ConstraintViolation(
            a.path, a.line, a.kind.value, a.text, _rule_for(constraints.rules, a.kind)
        )
        for a in detect_additions(added, file_diffs)
        if a.kind in constraints.forbidden_kinds
    ]
    return found


def _violation_line(violation: ConstraintViolation) -> str:
    if violation.line is None:
        return f"- {violation.path} (new file) adds {violation.label}"
    return (
        f"- {violation.path}:{violation.line} adds {violation.label}: "
        f"{describe_added_line(violation.text)}"
    )


def _rule_origin(rule: ConstraintRule) -> str:
    """Where *rule* came from, for its breach line."""
    if rule.from_row:
        return f"recorded on the cw row with `{OPERATOR_CONSTRAIN_COMMAND}`"
    dated = f", dated {rule.dated}" if rule.dated else ""
    author = rule.author or "an unknown author"
    return f"from the auto-dev-preflight-resolutions comment by {author}{dated}"


def constraint_breach(
    worktree: Path,
    baseline: CycleBaseline,
    constraints: OperatorConstraints,
    cycle: int,
) -> FenceBreach | None:
    """Return the ``codex_fix_constraint_violation`` park, or ``None``."""
    violations = find_violations(worktree, baseline, constraints)
    if not violations:
        return None
    lines = [
        f"codex fix cycle {cycle} introduced something a binding operator "
        "constraint rules out; the cycle was not committed."
    ]
    for rule in dict.fromkeys(v.rule for v in violations):
        sentence = redact_and_cap(
            rule.sentence, max_line_chars=_CONSTRAINT_SENTENCE_MAX_CHARS
        )
        lines.append(f'Constraint ({_rule_origin(rule)}): "{sentence}"')
    lines += [_violation_line(v) for v in violations]
    guard_switch = (
        f"To disable this guard for a lane, set `{CODEX_FIX_LOOP_GROWTH_GUARD_KEY}: "
        "false` on that lane in clients.yaml (or globally in orchestrator.yaml). "
        f"{LEFT_STAGED_HINT}"
    )
    if any(v.rule.from_row for v in violations):
        hint = (
            f"A constraint the operator recorded with `{OPERATOR_CONSTRAIN_COMMAND}` "
            "rules "
            "this out. It is append-only and cannot be superseded yet (#2968); if "
            "the finding that asked for the mechanism is wrong, settle it "
            f"({SETTLE_FINDING_HINT}). {guard_switch}"
        )
    else:
        hint = (
            "The resolutions comment rules this out. If the constraint "
            "is stale, post a newer `auto-dev-preflight-resolutions` comment that "
            "supersedes it and requeue REVIEW; otherwise settle the finding that "
            f"asked for the mechanism ({SETTLE_FINDING_HINT}). {guard_switch}"
        )
    details = redact_and_cap("\n".join(lines), max_line_chars=POSTED_TEXT_MAX_CHARS)
    paths = tuple(sorted({v.path for v in violations}))
    return FenceBreach(CODEX_FIX_CONSTRAINT_VIOLATION, paths, details, hint)
