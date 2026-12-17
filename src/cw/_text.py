"""Leaf text helpers shared by modules that must not import `cw.config` (#1409).

`redact` and `_bounded` originated in :mod:`cw.executor_diagnostics`, which
imports `cw.config`. `cw.native_daemon` needs both helpers too, but
`cw.config` imports `cw._config_migrate`, which imports `cw.native_daemon` —
so a module-level `cw.executor_diagnostics` import from `native_daemon` would
close that loop and break `import cw.config` outright. This module imports
nothing from `cw`, so both call sites can import it at module scope with no
cycle and no deferred-import lint suppression.

`cw.executor_diagnostics` re-exports `redact` and `_bounded` from here so its
existing callers are unaffected.
"""

from __future__ import annotations

import re

# Every bounded excerpt field is capped at this many characters. Matches
# codex_runner.py's stderr[-4000:] convention (and the former aider log-tail
# cap, removed in #3995) so callers never drift onto different caps.
_EXCERPT_LIMIT = 4000

_REDACTION_PLACEHOLDER = "<redacted>"

# Common secret shapes. Conservative and false-positive-tolerant: over-redacting
# a local diagnostics artifact is cheaper than leaking a token. The generic
# high-entropy rule only fires for a 32+ char run immediately preceded by ``=``
# or ``:`` (an assignment/header shape), so ordinary file paths are left alone.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9]{36}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]+"),
    re.compile(r"(?<=[=:])[A-Za-z0-9_-]{32,}"),
    # Closes a gap the generic rule above misses (#1482): its lookbehind
    # requires no space between "="/":" and the secret run, and has no
    # length-floor exemption for a literal "Authorization"/"token" marker,
    # so "Authorization: <token>" (colon-space, no "Bearer") and a short
    # "token=<value>" both pass through unredacted.
    re.compile(r"(?i)\b(?:Authorization|token)\s*[:=]\s*\S+"),
)


def _bounded(text: str) -> str:
    """Return *text* capped at :data:`_EXCERPT_LIMIT`, keeping the tail.

    When *text* exceeds the cap, the newest ``_EXCERPT_LIMIT`` characters are
    kept and a ``...[truncated, N chars omitted]...\\n`` marker is prepended so
    a reader knows the head was dropped (the tail carries the failure's last
    output, which is the diagnostically useful part).
    """
    if len(text) <= _EXCERPT_LIMIT:
        return text
    omitted = len(text) - _EXCERPT_LIMIT
    return f"...[truncated, {omitted} chars omitted]...\n{text[-_EXCERPT_LIMIT:]}"


def redact(text: str) -> str:
    """Replace known secret shapes in *text* with a redaction placeholder."""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(_REDACTION_PLACEHOLDER, text)
    return text


# Secret-withholding scanner (#4043). It lives in this leaf so modules that must
# not import `cw.stage_verification` (`merge_probe`, `codex_runner`) can withhold
# before they redact or cut. `cw.stage_verification.posted_text` re-exports it.
WITHHELD = "<source text withheld: looks like a secret assignment>"

# An assignment (`=` or `:`) to an identifier, dotted name or quoted key. The
# identifier is taken as one run, then checked for a secret word in Python, so a
# run holding many keywords is scanned once. A regex that wrapped the keyword in
# `[\w.]*` on both sides backtracked quadratically on such a run.
_ASSIGNMENT = re.compile(
    r"(?i)(?<![\w.\-])[\"']?([\w.\-]*[\w.])[\"']?\s*(?::\s*\w+\s*)?[:=]"
)
_SECRET_WORD = re.compile(
    r"(?i)secret|passw(?:or)?d|token|api[_-]?key|private[_-]?key|credential"
)
_AWS_KEY_ID = re.compile(r"\bA(?:KIA|SIA)[0-9A-Z]{16}\b")
_BEARER = re.compile(r"(?i)bearer")


def _secret_assignments(line: str) -> list[re.Match[str]]:
    """The assignment matches on *line* whose identifier names a secret.

    A non-secret match resumes the scan at the end of its identifier, not the end
    of the match: an annotation (``run: password=``) can hold the next secret
    assignment, and ``finditer`` would have swallowed it.
    """
    found: list[re.Match[str]] = []
    pos = 0
    while (match := _ASSIGNMENT.search(line, pos)) is not None:
        if _SECRET_WORD.search(match.group(1)):
            found.append(match)
            pos = match.end()
        else:
            pos = match.end(1)
    return found


def looks_like_secret(line: str) -> bool:
    """Whether *line* assigns a secret-named identifier or holds an AWS key id."""
    return bool(_secret_assignments(line) or _AWS_KEY_ID.search(line))


def _awaits_value(line: str) -> bool:
    """Whether a secret *line* ends at its operator, so the value is on the next line.

    Uses the last secret assignment on the line, so ``a_token=1 b_token=`` awaits
    a value. A trailing ``Bearer`` scheme word still awaits the token.
    """
    matches = _secret_assignments(line)
    if not matches:
        return False
    rest = line[matches[-1].end() :].strip()
    return rest == "" or _BEARER.fullmatch(rest) is not None


def withhold_secret_lines(text: str, *, unescape: bool = False) -> str:
    """Replace secret lines of *text* with WITHHELD, and a value after a bare marker.

    A blank line is kept and does not clear the pending state, so the value after
    it is still withheld. A plain value line clears the state: withholding is
    bounded to one non-blank line per marker. *unescape* checks each line with
    ``\\"`` read as ``"``, for JSON-escaped output.
    """
    out: list[str] = []
    owed = False
    for line in text.splitlines():
        if not line.strip():
            out.append(line)
            continue
        probe = line.replace('\\"', '"') if unescape else line
        secret = looks_like_secret(probe)
        if owed or secret:
            out.append(WITHHELD)
            owed = secret and _awaits_value(probe)
        else:
            out.append(line)
    return "\n".join(out)
