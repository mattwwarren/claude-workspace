"""Per-ticket flow counts for ``cw usage-report --flow`` (#4244, RFC 0024 M0)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FlowTokens:
    """Token figures of the flow report; ``uncached = input - cached``."""

    uncached_input_tokens: int
    output_tokens: int
    cached_input_tokens: int
