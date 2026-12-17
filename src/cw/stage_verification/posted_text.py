"""The one redact-and-cap helper for text a fix-loop guard posts (#2633).

Every string a guard derives from added source lines or subprocess output and
posts to the tracker (hook output, growth and constraint ``details`` lines)
goes through here, so the guards cannot drift apart. :func:`redact_and_cap`
runs :func:`cw._text.redact` over the whole text first, so no cap can split a
secret and leave a prefix behind, then applies a per-line, a line-count and a
total cap. ``cw._text.redact`` misses short ``password=...`` values and AWS
key ids, so :func:`describe_added_line` and :func:`withhold_secret_lines`
withhold a line outright when it looks like an assignment to a secret-named
identifier or carries an AWS access key id. The scanner itself lives in
:mod:`cw._text` (#4043), so leaf modules can withhold without importing this
package; it is re-exported here for its existing callers.
"""

from __future__ import annotations

import re

from cw._text import (
    WITHHELD,
    looks_like_secret,
    redact,
    withhold_secret_lines,
)

ADDED_LINE_MAX_CHARS = 120
POSTED_TEXT_MAX_CHARS = 2000
TRUNCATION_MARKER = "...[truncated]"
_MARKER_BYTES = len(TRUNCATION_MARKER.encode("utf-8"))
OUTPUT_TAIL_CHARS = 500

_SECRET_SCANNER = re.compile(
    r"(?i)gitleaks|detect-secrets|detect_secrets|trufflehog|secretlint|git-secrets"
    r"|ggshield|detect-private-key|detect-aws-credentials"
    r"|(?:secret|credential|token|password|api[-_ ]?key)s?[-_ ]?"
    r"(?:scan|check|detect|lint|leak)"
)


def is_secret_scanner(output: str, hook_names: str) -> bool:
    """Whether the output or the hook/gate's name points at a secret scanner."""
    return bool(_SECRET_SCANNER.search(output) or _SECRET_SCANNER.search(hook_names))


__all__ = [
    "ADDED_LINE_MAX_CHARS",
    "OUTPUT_TAIL_CHARS",
    "POSTED_TEXT_MAX_CHARS",
    "TRUNCATION_MARKER",
    "WITHHELD",
    "describe_added_line",
    "is_secret_scanner",
    "looks_like_secret",
    "redact_and_cap",
    "redact_and_cap_bytes",
    "redacted_tail",
    "withhold_secret_lines",
]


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


def redacted_tail(text: str, *, max_line_chars: int = ADDED_LINE_MAX_CHARS) -> str:
    """The end of subprocess *text*, secrets withheld before anything is cut.

    A cut first could drop the ``password =`` or token prefix that marks a
    secret and keep its value. JSON output escapes the quotes of a quoted source
    line, so each line is also checked unescaped. A value on the line after a
    bare marker (``token:`` then the value) is withheld too. *max_line_chars*
    is the per-line cap applied after the 500-character tail is taken.
    """
    safe = withhold_secret_lines(text.strip(), unescape=True)
    return redact_and_cap(
        redact(safe)[-OUTPUT_TAIL_CHARS:], max_line_chars=max_line_chars
    )


def describe_added_line(text: str) -> str:
    """The postable form of one added source line: withheld, or redacted and capped.

    Deliberately no next-line withholding: this takes one added source line at a
    time, so there is no following line to withhold (#4043).
    """
    return WITHHELD if looks_like_secret(text) else redact_and_cap(text)
