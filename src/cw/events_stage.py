"""Stage-event payload validation for the orchestrator event bus.

Split out of ``cw.events`` to keep that module under its size ceiling
(#4039). ``cw.events`` re-imports these names, so existing ``from cw.events
import _STAGE_EVENT_TYPES`` call sites keep working.
"""

from __future__ import annotations

from typing import Any

from cw.exceptions import CwError
from cw.models import OrchestratorEventType
from cw.models.enums import STAGE_IDENTIFIERS

# Event types whose payload carries the closed headless-contract §10.2 stage
# vocabulary in ``stage`` (required) and ``prev_stage`` (optional) (#2429,
# moved here from ``cw.cli.queues`` by #2443 so every caller of
# ``record_event`` -- not just ``cw event record`` -- is validated).
_STAGE_EVENT_TYPES = frozenset(
    {OrchestratorEventType.STAGE_ENTERED, OrchestratorEventType.STAGE_ERRORED}
)


def _validate_stage_payload(payload_dict: dict[str, Any]) -> None:
    """Reject a stage-event payload whose stage fields leave the §10.2 enum.

    ``stage`` is required, so a missing one fails the membership test the
    same way a typo does. ``prev_stage`` is optional and checked only when
    present. ``error_kind`` is an open enum (§10.3) and is not checked.
    """
    valid = ", ".join(sorted(STAGE_IDENTIFIERS))
    stage = payload_dict.get("stage")
    if stage not in STAGE_IDENTIFIERS:
        msg = f"Unknown stage '{stage}'. Valid stages: {valid}"
        raise CwError(msg)
    prev_stage = payload_dict.get("prev_stage")
    if prev_stage is not None and prev_stage not in STAGE_IDENTIFIERS:
        msg = f"Unknown prev_stage '{prev_stage}'. Valid stages: {valid}"
        raise CwError(msg)
