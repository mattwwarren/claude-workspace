"""The IMPL stage's cw-decided park: blocker reasons and ``ImplBlock`` (#3710).

Carved out of ``cw.codex_impl._result`` so the stage-verification modules can
build an IMPL park without importing the codex IMPL package, which would cycle
through its ``__init__``. ``_result`` re-imports these names for its own use.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final

#: Existing blocker reasons the IMPL stage reuses (none is new to the vocabulary).
IMPL_FAILED: Final = "impl_failed"
PLAN_MISSING: Final = "plan_missing"
IMPL_BLOCKED: Final = "blocked"

#: The codex IMPL gate repair friction token prefix (#4248); the suffix is a
#: ``GateRepairOutcome`` value. Kept here so the usage report reads it without
#: importing the codex IMPL package (#4259).
GATE_REPAIR_FRICTION_PREFIX: Final = "impl_gate_repair"


class RefusalKind(StrEnum):
    """What kind of refusal an :class:`ImplBlock` is (RFC 0024 I1, #4248).

    The blocker reason is shared by gate and non-gate refusals, so the kind
    types them. ``OTHER`` is the default: a refusal is not repairable unless a
    site names its kind.
    """

    OTHER = "other"
    QUALITY_GATE_RED = "quality_gate_red"
    RUFF = "ruff"
    MYPY_TOUCHED = "mypy_touched"
    MYPY_BASELINE = "mypy_baseline"
    REPAIR_FAILED = "repair_failed"


#: The kinds one repair turn may follow (RFC 0024 D-I2); everything else is
#: parked as before. A secret-scanner red is ``OTHER``: its output must never
#: reach a model.
REPAIRABLE_KINDS: Final[frozenset[RefusalKind]] = frozenset(
    {
        RefusalKind.QUALITY_GATE_RED,
        RefusalKind.RUFF,
        RefusalKind.MYPY_TOUCHED,
        RefusalKind.MYPY_BASELINE,
    }
)


@dataclass(frozen=True)
class ImplBlock:
    """A cw-decided IMPL park: the reason, details and status.

    The one block value the guard, gate and feedback functions return, so no
    REVIEW-worded fence or gate text reaches an IMPL result. *status* is
    ``blocked`` except for the empty-diff park (``empty_diff_blocked``).
    """

    reason: str
    details: str
    retry_eligible: bool = False
    status: str = IMPL_BLOCKED
    kind: RefusalKind = RefusalKind.OTHER
