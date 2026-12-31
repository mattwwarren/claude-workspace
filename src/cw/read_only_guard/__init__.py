"""Verify read-only roles around their turn (#4249, RFC 0024 S1).

A leaf package: at module scope it depends only on ``cw._git``,
``cw.tolerated_paths``, ``cw.events``, ``cw.exceptions`` and ``cw.models``.

- :mod:`._snapshot` reads the before/after state (:class:`TurnSnapshot`) and
  the git-free scratch variant.
- :mod:`._verify` holds the guards (:class:`ReadOnlyTurnGuard`,
  :class:`ScratchTurnGuard`), :class:`TurnOwner`, and the refusal.
- :mod:`._restore` preserves, audits and restores an attributable write
  under ``refs/cw/read-only-role-writes/``.
"""

from __future__ import annotations

from cw.read_only_guard._restore import REF_ROOT
from cw.read_only_guard._snapshot import (
    AUTHORITATIVE_CW_ARTIFACTS,
    ROUND_VERDICT_DIRS,
    SnapshotDiff,
    TurnSnapshot,
    diff_snapshots,
    scratch_snapshot,
    take_snapshot,
)
from cw.read_only_guard._verify import (
    AGGREGATOR_ROLE,
    CLAUDE_SESSION_REVIEW_ROLE,
    COURIER_ROLE,
    ENGINE_TURN_ROLE,
    FINALIZE_ROLE,
    MAX_DETAIL_PATHS,
    PLAN_ROLE,
    READ_ONLY_ROLE_WROTE,
    SESSION_REVIEW_ROLE,
    SNAPSHOT_FAILED,
    UNVERIFIABLE,
    ReadOnlyTurnGuard,
    ReadOnlyTurnRefusedError,
    ScratchTurnGuard,
    TurnOwner,
)

__all__ = [
    "AGGREGATOR_ROLE",
    "AUTHORITATIVE_CW_ARTIFACTS",
    "CLAUDE_SESSION_REVIEW_ROLE",
    "COURIER_ROLE",
    "ENGINE_TURN_ROLE",
    "FINALIZE_ROLE",
    "MAX_DETAIL_PATHS",
    "PLAN_ROLE",
    "READ_ONLY_ROLE_WROTE",
    "REF_ROOT",
    "ROUND_VERDICT_DIRS",
    "SESSION_REVIEW_ROLE",
    "SNAPSHOT_FAILED",
    "UNVERIFIABLE",
    "ReadOnlyTurnGuard",
    "ReadOnlyTurnRefusedError",
    "ScratchTurnGuard",
    "SnapshotDiff",
    "TurnOwner",
    "TurnSnapshot",
    "diff_snapshots",
    "scratch_snapshot",
    "take_snapshot",
]
