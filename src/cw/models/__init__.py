"""Pydantic models for session state and client configuration.

Package split (#1320). The historical flat ``cw.models`` module (1531 lines) is
now a package, one submodule per concern, wired in strict dependency order so
each submodule only imports from those above it (no cycles):

- ``enums`` — StrEnums and enum-derived frozenset/tuple constants. The DAG
  root: depends on nothing else in the package. Itself a package (#3739).
- ``events`` — ``OrchestratorEvent``, ``PrState``, ``ShippedRedEpisode``, ``WatchedPr``.
- ``focus`` — ``FocusEntry`` (the ``cw focus`` session pointer, #1644). Also a
  DAG root: imports nothing else in the package.
- ``codex_legacy_recovery`` — ``CodexLegacyRecoveryMarker`` and its entry
  models and enums, the ``cw codex migrate-legacy`` run record (#2389).
  Depends only on ``enums``.
- ``tasks`` — ``TicketTask``, ``DispatchPlan``, ``DevQueueStore``, the shared
  recipe-key validators, ``DEV_QUEUE_SCHEMA_VERSION``, ``DEFAULT_LANE``, and
  the ``PLAN_*_FINGERPRINT_KEY`` wire-key constants (#2102). Itself a package
  (#2999) with its own submodule DAG (``schema``, ``keys``, ``validators``,
  ``records``, ``ticket_task``, ``store``); see its ``__init__``.
- ``orchestrator_config`` — lane/pipeline/orchestrator config models and their
  operator-forward defaults. Itself a package (#2497) with its own submodule
  DAG (``constants``, ``concurrency``, ``hooks``, ``stage``, ``lane``,
  ``operator_forward``, ``orchestrator``); see its ``__init__``.
- ``park_comment_marker`` — ``ParkCommentMarker`` and its reader, the #2135
  worker-recorded park evidence. Its own module rather than a tenant of
  ``orchestrator_config.constants`` (where the sibling ``agent_spawn_stamp``
  accessors live), which holds only dependency-free constants and helpers.
- ``review_feedback`` — strict ``ReviewFeedback`` payload for a bounded review
  report. A DAG root that depends only on Pydantic and the standard library.
- ``review_engine_summary`` — the strict ``ReviewEngineSummary`` contract a
  repo review engine writes (#3036). A pure-pydantic DAG root, not
  re-exported: import it by submodule path, as ``review_history`` and
  ``ticket_view`` are.
- ``review_engine_manifest`` — the strict ``EngineManifest`` contract of a
  repo review engine's ``cw-engine.json`` (#3216). Also a pure-pydantic DAG
  root, not re-exported: import it by submodule path.
- ``review_attestation`` — the lenient row-state ``ReviewAttestation``, the
  head-pinned review sign-off (#3040). A pure-pydantic DAG root that
  ``tasks.ticket_task`` imports; not re-exported, import it by submodule path.
- ``pr_ref`` — ``PrRef``, the typed (optionally cross-repo) PR reference a
  dependency hold waits on (#3634). A pure-pydantic DAG root that
  ``tasks.ticket_task`` imports; not re-exported, import it by submodule path.
- ``session_inbox`` — ``SessionInboxMessage``, one operator message in a
  session's inbound mailbox (#2212). Also a DAG root.
- ``worker_effort`` — ``WorkerEffort``, the closed per-client effort level for
  Claude workers (#2350). A DAG root, re-exported here.
- ``worker_profile`` — ``WorkerProfile``, the opt-in per-client or per-lane worker
  profile block (RFC 0022 P1, #4104). A pure-pydantic DAG root that ``client``
  and ``orchestrator_config.lane`` import; imported by submodule path, not
  re-exported.
- ``session`` — ``LocalLivenessBackend``, ``LocalLivenessHandle``, ``Session``.
- ``bindings`` — ``Bindings`` and the per-role binding models of a client's
  ``bindings`` block (RFC 0019 R1, #3702). Depends only on
  ``orchestrator_config.constants`` and ``cw.tracker``; imported by submodule
  path, not re-exported.
- ``client`` — ``ClientConfig`` and ``DEFAULT_AUTO_PURPOSES``.
- ``branch`` — ``resolve_feature_branch`` and ``resolve_base_branch``, the per-row
  branch seams (#2948, #3779).
  Imports ``client`` and ``tasks`` only under ``TYPE_CHECKING``.
- ``state`` — ``CwState`` and ``CW_STATE_SCHEMA_VERSION`` (the DAG leaf).

This ``__init__`` re-exports the full historical public + private surface so
every ``from cw.models import X`` import site keeps working unchanged.
- ``capabilities`` — per-harness capability declarations (RFC 0019 H1, #3708).
  A frozen pure-data model, imported by submodule path, not re-exported here.
"""

from __future__ import annotations

from cw.models.branch import resolve_base_branch, resolve_feature_branch
from cw.models.client import DEFAULT_AUTO_PURPOSES, ClientConfig
from cw.models.codex_legacy_recovery import (
    CODEX_LEGACY_RECOVERY_SCHEMA_VERSION,
    CodexLegacyDisposition,
    CodexLegacyRecoveryMarker,
    LegacyRecoveryStatus,
    Outcome,
    PendingOutcome,
    UnresolvedEntry,
)
from cw.models.enums import (
    OCCUPIED_LANE_STATUSES,
    TERMINAL_QUEUE_STATUSES,
    TERMINAL_SESSION_STATUSES,
    WORKER_PURPOSES,
    CodexHarvestOutcome,
    CompletionReason,
    DispatchSkipReason,
    LastResultSource,
    LivenessBucket,
    OrchestratorEventType,
    QueueItemStatus,
    ReapPolicy,
    ReapReason,
    ReasoningEffort,
    SandboxMode,
    SessionOrigin,
    SessionPurpose,
    SessionStatus,
    Stage,
)
from cw.models.events import (
    OrchestratorEvent,
    PrState,
    ShippedRedEpisode,
    WatchedPr,
)
from cw.models.focus import FocusEntry
from cw.models.orchestrator_config import (
    _DEFAULT_OPERATOR_EVENT_TYPES,
    _DEFAULT_OPERATOR_TASK_TRANSITION_STATUSES,
    _USAGE_LIMIT_BACKOFF_SECONDS,
    AGENT_SPAWN_LAST_STAMPED_AT_KEY,
    AGENT_SPAWN_SESSION_ID_KEY,
    AGENT_SPAWN_STAMP_KEY,
    AGENT_SPAWN_UNRESOLVED_COUNT_KEY,
    BASH_TOOL_NAME,
    CLAUDE_NATIVE_BACKEND,
    CODEX_BACKEND,
    CONTEXT_JSON_RELATIVE_PATH,
    DEFAULT_DISK_PRESSURE_MIN_FREE_GB,
    DEFAULT_DISK_PRESSURE_MIN_FREE_INODE_FRACTION,
    DEFAULT_DISK_PRESSURE_MIN_FREE_INODES,
    DEFAULT_GLOBAL_ATTEMPT_CEILING,
    HOOK_CONTEXT_RELATIVE_PATH,
    LOCAL_BACKEND,
    MONITOR_TOOL_NAME,
    OPENCODE_BACKEND,
    STAGED_EMIT_RESULT_KEY,
    WORKER_TMPDIR_RELATIVE_PATH,
    ClientConcurrencyOverride,
    ConcurrencyOverrides,
    EventHookRegistry,
    HookRule,
    LaneConcurrencyOverride,
    LaneConfig,
    OperatorChannelForward,
    OrchestratorConfig,
    StageExecutorConfig,
    StagePipelineConfig,
    extract_unresolved_spawn_count,
)
from cw.models.park_comment_marker import (
    PARK_COMMENT_MARKER_KEY,
    ParkCommentMarker,
    read_park_comment_marker,
)
from cw.models.review_feedback import ReviewFeedback
from cw.models.session import (
    DEFAULT_LOCAL_LIVENESS_BACKEND,
    LocalLivenessBackend,
    LocalLivenessHandle,
    Session,
    counts_toward_client_ceiling,
    new_session_id,
)
from cw.models.session_inbox import SessionInboxMessage
from cw.models.state import CW_STATE_SCHEMA_VERSION, CwState
from cw.models.tasks import (
    _SAFE_TICKET_ID,
    DEFAULT_LANE,
    DEFAULT_STAGE,
    DEV_QUEUE_SCHEMA_VERSION,
    MUST_FIX_OVERRIDE_KEY,
    PARK_ON_ABANDONED_EXIT_KEY,
    PLAN_APPROVED_FINGERPRINT_KEY,
    PLAN_DRAFT_FINGERPRINT_KEY,
    PLAN_PROMOTED_KEY,
    SCOPE_DRIFT_APPROVED_EXTRA_FILES_KEY,
    SCOPE_DRIFT_APPROVED_HEAD_KEY,
    DevQueueStore,
    DispatchPlan,
    LaunchedFixWorker,
    LaunchMarker,
    MustFixOverride,
    PendingFixDispatch,
    ReviewEngineAllow,
    TicketTask,
    UsageLimitAct,
    _validate_gate_recipe_keys,
    _validate_review_recipe_keys,
    occupies_lane_slot,
)
from cw.models.worker_effort import WorkerEffort

__all__ = [
    "AGENT_SPAWN_LAST_STAMPED_AT_KEY",
    "AGENT_SPAWN_SESSION_ID_KEY",
    "AGENT_SPAWN_STAMP_KEY",
    "AGENT_SPAWN_UNRESOLVED_COUNT_KEY",
    "BASH_TOOL_NAME",
    "CLAUDE_NATIVE_BACKEND",
    "CODEX_BACKEND",
    "CODEX_LEGACY_RECOVERY_SCHEMA_VERSION",
    "CONTEXT_JSON_RELATIVE_PATH",
    "CW_STATE_SCHEMA_VERSION",
    "DEFAULT_AUTO_PURPOSES",
    "DEFAULT_DISK_PRESSURE_MIN_FREE_GB",
    "DEFAULT_DISK_PRESSURE_MIN_FREE_INODES",
    "DEFAULT_DISK_PRESSURE_MIN_FREE_INODE_FRACTION",
    "DEFAULT_GLOBAL_ATTEMPT_CEILING",
    "DEFAULT_LANE",
    "DEFAULT_LOCAL_LIVENESS_BACKEND",
    "DEFAULT_STAGE",
    "DEV_QUEUE_SCHEMA_VERSION",
    "HOOK_CONTEXT_RELATIVE_PATH",
    "LOCAL_BACKEND",
    "MONITOR_TOOL_NAME",
    "MUST_FIX_OVERRIDE_KEY",
    "OCCUPIED_LANE_STATUSES",
    "OPENCODE_BACKEND",
    "PARK_COMMENT_MARKER_KEY",
    "PARK_ON_ABANDONED_EXIT_KEY",
    "PLAN_APPROVED_FINGERPRINT_KEY",
    "PLAN_DRAFT_FINGERPRINT_KEY",
    "PLAN_PROMOTED_KEY",
    "SCOPE_DRIFT_APPROVED_EXTRA_FILES_KEY",
    "SCOPE_DRIFT_APPROVED_HEAD_KEY",
    "STAGED_EMIT_RESULT_KEY",
    "TERMINAL_QUEUE_STATUSES",
    "TERMINAL_SESSION_STATUSES",
    "WORKER_PURPOSES",
    "WORKER_TMPDIR_RELATIVE_PATH",
    "_DEFAULT_OPERATOR_EVENT_TYPES",
    "_DEFAULT_OPERATOR_TASK_TRANSITION_STATUSES",
    "_SAFE_TICKET_ID",
    "_USAGE_LIMIT_BACKOFF_SECONDS",
    "ClientConcurrencyOverride",
    "ClientConfig",
    "CodexHarvestOutcome",
    "CodexLegacyDisposition",
    "CodexLegacyRecoveryMarker",
    "CompletionReason",
    "ConcurrencyOverrides",
    "CwState",
    "DevQueueStore",
    "DispatchPlan",
    "DispatchSkipReason",
    "EventHookRegistry",
    "FocusEntry",
    "HookRule",
    "LaneConcurrencyOverride",
    "LaneConfig",
    "LastResultSource",
    "LaunchMarker",
    "LaunchedFixWorker",
    "LegacyRecoveryStatus",
    "LivenessBucket",
    "LocalLivenessBackend",
    "LocalLivenessHandle",
    "MustFixOverride",
    "OperatorChannelForward",
    "OrchestratorConfig",
    "OrchestratorEvent",
    "OrchestratorEventType",
    "Outcome",
    "ParkCommentMarker",
    "PendingFixDispatch",
    "PendingOutcome",
    "PrState",
    "QueueItemStatus",
    "ReapPolicy",
    "ReapReason",
    "ReasoningEffort",
    "ReviewEngineAllow",
    "ReviewFeedback",
    "SandboxMode",
    "Session",
    "SessionInboxMessage",
    "SessionOrigin",
    "SessionPurpose",
    "SessionStatus",
    "ShippedRedEpisode",
    "Stage",
    "StageExecutorConfig",
    "StagePipelineConfig",
    "TicketTask",
    "UnresolvedEntry",
    "UsageLimitAct",
    "WatchedPr",
    "WorkerEffort",
    "_validate_gate_recipe_keys",
    "_validate_review_recipe_keys",
    "counts_toward_client_ceiling",
    "extract_unresolved_spawn_count",
    "new_session_id",
    "occupies_lane_slot",
    "read_park_comment_marker",
    "resolve_base_branch",
    "resolve_feature_branch",
]
