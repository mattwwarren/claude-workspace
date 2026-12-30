"""Builders for the operator stage stops (``impl_gate`` / ``review_gate``, #4420).

Plain functions, no fixtures. ``no_stop_client`` is the client every test hands
to the stage-advance seam when stops are not what it is about.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.models import ClientConfig, LaneConfig
from tests._shared.default_paths import default_path

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


def no_stop_client(name: str = "test-client") -> ClientConfig:
    """A client with neither stop set, on the client or on any lane."""
    return ClientConfig(name=name, workspace_path=default_path("ws"))


def stop_client(
    name: str = "test-client",
    *,
    impl: bool = False,
    review: bool = False,
    workspace: Path | None = None,
    lanes: Sequence[LaneConfig] = (),
    **fields: object,
) -> ClientConfig:
    """A client whose client-level stops are the ones named; *lanes* as given."""
    return ClientConfig.model_validate(
        {
            "name": name,
            "workspace_path": workspace or default_path("ws"),
            "default_branch": "main",
            "impl_gate": "manual" if impl else None,
            "review_gate": "manual" if review else None,
            "lanes": list(lanes),
            **fields,
        }
    )
