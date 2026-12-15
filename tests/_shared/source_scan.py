"""Cheap candidate selection for repository-wide Python identifier checks."""

from __future__ import annotations

import unicodedata


def mentions_identifier(source: str, *names: str) -> bool:
    """Skip parsing only when none of these Python names can occur.

    The parser normalizes identifiers with NFKC. Keep scanning the original
    source with the AST for actual matches, including context and line numbers.
    This filter is unsuitable for string values, which may contain escapes.
    """
    normalized = unicodedata.normalize("NFKC", source)
    return any(name in normalized for name in names)
