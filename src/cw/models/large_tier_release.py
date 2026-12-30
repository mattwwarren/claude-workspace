"""The ``large_tier_release`` setting: what clears the large-tier ship check (#4209).

A ``large``-tier ticket ships only when finalize's Step 4.0 finds a recorded
review approval that still covers the head. This setting names what else, if
anything, may stand in for that approval:

- ``approval`` (the default): only a recorded review approval valid for the
  head. Exactly the behaviour before the setting existed.
- ``attestation``: a valid review sign-off attestation for the shipping head
  also clears it, when it meets every condition in
  :func:`cw.large_tier_release.attestation_release_problem`. Any failed
  condition falls back to ``approval``.
- ``off``: the tier never blocks FINALIZE for the lane.

It is set per lane (``LaneConfig.large_tier_release``) with a client-level
default (``ClientConfig.large_tier_release``). A leaf module: the lane and client
models both import it, so it imports nothing from ``cw``.
"""

from __future__ import annotations

from typing import Final, Literal, get_args

LargeTierRelease = Literal["approval", "attestation", "off"]

LARGE_TIER_RELEASE_APPROVAL: Final[LargeTierRelease] = "approval"
LARGE_TIER_RELEASE_ATTESTATION: Final[LargeTierRelease] = "attestation"
LARGE_TIER_RELEASE_OFF: Final[LargeTierRelease] = "off"

#: The floor when neither the lane nor the client names a value.
DEFAULT_LARGE_TIER_RELEASE: Final[LargeTierRelease] = LARGE_TIER_RELEASE_APPROVAL

LARGE_TIER_RELEASE_VALUES: Final[tuple[str, ...]] = get_args(LargeTierRelease)

#: Where a resolved value came from, most specific first.
SOURCE_LANE: Final = "lane"
SOURCE_CLIENT: Final = "client"
SOURCE_DEFAULT: Final = "default"
