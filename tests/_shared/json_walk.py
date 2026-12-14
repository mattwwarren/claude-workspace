"""JSON walkers shared by the privacy tests. Moved from
``tests/test_usage_flow.py`` (#4251) so the replay tool's privacy test can reuse it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator


def json_strings(value: object) -> Iterator[str]:
    """Yield every string in a decoded JSON value: dict keys and values, list items."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from json_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from json_strings(item)
