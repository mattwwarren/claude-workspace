"""RFC 0005 A2/E1/F3 — StageExecutor seam and its backends.

Split by concern into submodules; this package re-exports the flat surface the
former ``cw/executor.py`` module exposed so import sites stay stable:

- ``core``     — StageExecutor Protocol, ClaudeNativeExecutor, codex capability
                 probe, the shared executor-direct completion door, and the
                 shared fire-and-forget spawn skeleton.
- ``opencode`` — OpencodeExecutor.
- ``codex``    — CodexExecutor.
- ``_resolve`` — backend/lane resolution (imports all three executors).
- ``_codex_routes`` — which steps of a lane run on codex (#4566).
- ``_preflight`` — the call into the generic stage pre-flight
                 (``cw.stage_preflight``) the opencode and codex
                 pre-flights share (RFC 0019 H2).

Patch a name where its bare-name lookup happens (e.g.
``cw.executor.codex.shutil``), not on this package.
"""

from cw.executor._codex_routes import codex_routed_steps
from cw.executor._resolve import (
    _lane_pipeline,
    finalize_in_pipeline,
    pipeline_position,
    resolve_executor,
    resolve_executor_config,
    resolve_pipeline_stages,
    stage_runs_on_codex,
)
from cw.executor.codex import CodexExecutor, _codex_preflight
from cw.executor.core import (
    _DEFAULT_PROBE_TIMEOUT_SECONDS,
    CODEX_NOT_FOUND,
    CODEX_VERSION_PROBE_TIMEOUT,
    CODEX_VERSION_UNKNOWN,
    ClaudeNativeExecutor,
    CodexCapabilityDiagnosis,
    StageExecutor,
    _complete_session_via_door,
    _persist_runtime_error_diagnostics,
    _PreflightOK,
    codex_capability_diagnosis,
    post_launch_recovery_guidance,
)
from cw.executor.opencode import OpencodeExecutor, _opencode_preflight

__all__ = [
    "CODEX_NOT_FOUND",
    "CODEX_VERSION_PROBE_TIMEOUT",
    "CODEX_VERSION_UNKNOWN",
    "_DEFAULT_PROBE_TIMEOUT_SECONDS",
    "ClaudeNativeExecutor",
    "CodexCapabilityDiagnosis",
    "CodexExecutor",
    "OpencodeExecutor",
    "StageExecutor",
    "_PreflightOK",
    "_codex_preflight",
    "_complete_session_via_door",
    "_lane_pipeline",
    "_opencode_preflight",
    "_persist_runtime_error_diagnostics",
    "codex_capability_diagnosis",
    "codex_routed_steps",
    "finalize_in_pipeline",
    "pipeline_position",
    "post_launch_recovery_guidance",
    "resolve_executor",
    "resolve_executor_config",
    "resolve_pipeline_stages",
    "stage_runs_on_codex",
]
