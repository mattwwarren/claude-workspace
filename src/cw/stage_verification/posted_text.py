"""The one redact-and-cap helper for text a fix-loop guard posts (#2633).

Every string a guard derives from added source lines or subprocess output and
posts to the tracker (hook output, growth and constraint ``details`` lines)
goes through here, so the guards cannot drift apart. :func:`redact_and_cap`
runs :func:`cw._text.redact` over the whole text first, so no cap can split a
secret and leave a prefix behind, then applies a per-line, a line-count and a
total cap. ``cw._text.redact`` misses short ``password=...`` values and AWS
key ids, so :func:`describe_added_line` and :func:`withhold_secret_lines`
withhold a line outright when it looks like an assignment to a secret-named
identifier or carries an AWS access key id.
"""

from __future__ import annotations

import re

from cw._text import redact

ADDED_LINE_MAX_CHARS = 120
POSTED_TEXT_MAX_CHARS = 2000
TRUNCATION_MARKER = "...[truncated]"
_MARKER_BYTES = len(TRUNCATION_MARKER.encode("utf-8"))
OUTPUT_TAIL_CHARS = 500
WITHHELD = "<source text withheld: looks like a secret assignment>"

# An assignment (`=` or `:`) to an identifier, dotted name or quoted key whose
# token contains a secret-ish word. Anchored at a token start so `monkey_patch`
# never matches.
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(?<![\w.])[\"']?[\w.]*"
    r"(?:secret|passw(?:or)?d|token|api[_-]?key|private[_-]?key|credential)"
    r"[\w.]*[\"']?\s*(?::\s*\w+\s*)?[:=]"
)
_AWS_KEY_ID = re.compile(r"\bA(?:KIA|SIA)[0-9A-Z]{16}\b")


def looks_like_secret(line: str) -> bool:
    """Whether *line* assigns a secret-named identifier or holds an AWS key id."""
    return bool(_SECRET_ASSIGNMENT.search(line) or _AWS_KEY_ID.search(line))


def redact_and_cap(
    text: str,
    *,
    max_line_chars: int = ADDED_LINE_MAX_CHARS,
    max_lines: int | None = None,
    max_total_chars: int = POSTED_TEXT_MAX_CHARS,
) -> str:
    """Redact *text*, then cap each line, the line count and the total length.

    Appends :data:`TRUNCATION_MARKER` exactly once when anything was cut.
    """
    lines = redact(text).splitlines()
    cut = any(len(line) > max_line_chars for line in lines)
    lines = [line[:max_line_chars] for line in lines]
    if max_lines is not None and len(lines) > max_lines:
        lines, cut = lines[:max_lines], True
    out = "\n".join(lines)
    if len(out) > max_total_chars:
        out, cut = out[:max_total_chars], True
    return f"{out}{TRUNCATION_MARKER}" if cut else out


def redact_and_cap_bytes(text: str, *, cap_bytes: int) -> str:
    """Redact *text*, then cap it to *cap_bytes* of UTF-8, marker included.

    Lines are not cut at the 120-character posted-text default: the only bound
    is *cap_bytes*. The truncation marker always ends the text when cut, and a
    cut never splits a UTF-8 sequence.
    """
    capped = redact_and_cap(text, max_line_chars=cap_bytes, max_total_chars=cap_bytes)
    cut = capped.endswith(TRUNCATION_MARKER)
    body = capped.removesuffix(TRUNCATION_MARKER) if cut else capped
    raw = body.encode("utf-8")
    if not cut and len(raw) <= cap_bytes:
        return body
    budget = cap_bytes - _MARKER_BYTES
    return raw[:budget].decode("utf-8", errors="ignore") + TRUNCATION_MARKER


_BEARER = re.compile(r"(?i)bearer")


def _awaits_value(line: str) -> bool:
    """Whether a secret *line* ends at its operator, so the value is on the next line.

    Uses the last assignment match, so ``a_token=1 b_token=`` awaits a value.
    A trailing ``Bearer`` scheme word still awaits the token.
    """
    matches = list(_SECRET_ASSIGNMENT.finditer(line))
    if not matches:
        return False
    rest = line[matches[-1].end() :].strip()
    return rest == "" or _BEARER.fullmatch(rest) is not None


def _withhold_lines(lines: list[str], *, unescape: bool) -> list[str]:
    """Withhold secret lines, and the next non-blank line after a bare operator.

    A blank line is kept and does not clear the pending state. A plain value line
    clears it, so withholding is bounded to one non-blank line per marker.
    """
    out: list[str] = []
    owed = False
    for line in lines:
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
    return out


def withhold_secret_lines(text: str) -> str:
    """Replace secret lines of *text* with WITHHELD, and a value after a bare marker."""
    return "\n".join(_withhold_lines(text.splitlines(), unescape=False))


def redacted_tail(text: str) -> str:
    """The end of subprocess *text*, secrets withheld before anything is cut.

    A cut first could drop the ``password =`` or token prefix that marks a
    secret and keep its value. JSON output escapes the quotes of a quoted source
    line, so each line is also checked unescaped. A value on the line after a
    bare marker (``token:`` then the value) is withheld too.
    """
    safe = "\n".join(_withhold_lines(text.strip().splitlines(), unescape=True))
    return redact_and_cap(redact(safe)[-OUTPUT_TAIL_CHARS:])


def describe_added_line(text: str) -> str:
    """The postable form of one added source line: withheld, or redacted and capped."""
    return WITHHELD if looks_like_secret(text) else redact_and_cap(text)
