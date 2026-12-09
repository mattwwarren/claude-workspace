"""Static per-harness capability declarations (RFC 0019 H1, #3708).

These constants are data. The stage pre-flight (``cw.stage_preflight``, called
from ``cw.executor._preflight``) reads them to park a spawn before any agent
runs (RFC 0019 H2, #3709). ``clean_mode_supported``, ``engine_supported`` and
``CODEX_SUPPORTED_STAGES`` remain for their other readers; the parity tests in
``tests/test_executor_capabilities.py`` pin each declaration to those
predicates. No availability probe here: no ``shutil.which``, no
``build_argv``, so the declaration cannot change with the host's binaries.
"""

from __future__ import annotations

from cw.models.bindings import Harness
from cw.models.capabilities import (
    BindingProbeKind,
    ContextNarrowing,
    HarnessCapabilities,
    RepairEntry,
    ToolNarrowing,
    UsageSource,
)
from cw.models.enums import SandboxMode, Stage

# Ground: claude-native runs the full pipeline through the Skill tool, Agent
# subagents and hooks (the `.claude/commands/auto-dev-*.md` files). Its
# repair entry is `supported`: the commands define "Repair entry: no plan".
# Tool narrowing is the deny-list built by `build_disallowed_tools_arg`. Usage
# is read from the session transcript by `signal_stop` (token totals and a
# start-context figure, no dollar cost).
CLAUDE_NATIVE_CAPABILITIES = HarnessCapabilities(
    harness=Harness.CLAUDE_NATIVE,
    stages=frozenset({Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE}),
    skills=True,
    subagents=True,
    binding_probe=BindingProbeKind.ENABLED_PLUGINS_BRANCH,
    sandbox_modes=frozenset(),
    clean_mode_review=True,
    review_engine=True,
    repair_entry=RepairEntry.SUPPORTED,
    tool_narrowing=ToolNarrowing.PER_TOOL,
    # RFC 0022 P2 (#4105): ability, not enforcement (P3 #4106, P4 #4107). MCP
    # per server and skill sources can both be restricted.
    mcp_context_narrowing=ContextNarrowing.NARROWABLE,
    skill_context_narrowing=ContextNarrowing.NARROWABLE,
    usage_source=UsageSource.SIGNAL_STOP,
)

# Ground: `CODEX_SUPPORTED_STAGES` (codex.py:47-49). Codex IMPL consumes
# `review_feedback` itself (codex_impl/_run.py:196-199, 343, 420, via
# `verify_review_feedback`) and tolerates an adopted no-plan row
# (stage_verification/impl_gates.py:99-100), so its repair entry is
# `supported`. HARDEN is not declared, so the stage pre-flight parks it as
# `stage_unsupported` (formerly `codex_review_only`). Sandbox is the two
# `SandboxMode` values codex accepts. Narrowing is per tool
# (`-c mcp_servers.<server>.enabled_tools`); app-addressed bindings are
# per server, which O2 handles. Usage comes from the `--json` events.
CODEX_CAPABILITIES = HarnessCapabilities(
    harness=Harness.CODEX,
    stages=frozenset({Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE}),
    skills=False,
    subagents=False,
    binding_probe=BindingProbeKind.BACKEND_MCP_CONFIG,
    sandbox_modes=frozenset({SandboxMode.READ_ONLY, SandboxMode.WORKSPACE_WRITE}),
    clean_mode_review=True,
    review_engine=True,
    repair_entry=RepairEntry.SUPPORTED,
    tool_narrowing=ToolNarrowing.PER_TOOL,
    # RFC 0022 P2 (#4105): MCP is INHERENT, since `_disable_others`
    # (tracker_io/_argv.py:120) already disables every non-target server on each
    # codex argv. Skills are NONE: codex has no skill loader to restrict.
    mcp_context_narrowing=ContextNarrowing.INHERENT,
    skill_context_narrowing=ContextNarrowing.NONE,
    usage_source=UsageSource.CODEX_JSON_EVENTS,
)

# Ground: opencode's FINALIZE prompt points at the claude-native
# auto-dev-finalize.md, whose Claude-only steps no real opencode run has
# verified (RFC 0018 B1, #3059), so opencode does NOT declare FINALIZE and the
# stage pre-flight parks it (and HARDEN) as `stage_unsupported`. `repair_entry`
# is `blocks_any_feedback`: the opencode IMPL prompt reads no feedback (#2983).
# Usage is unavailable because
# the backend output is unpinned (`BACKEND_OUTPUT_UNPINNED`).
OPENCODE_CAPABILITIES = HarnessCapabilities(
    harness=Harness.OPENCODE,
    stages=frozenset({Stage.PLAN, Stage.IMPL, Stage.REVIEW}),
    skills=False,
    subagents=False,
    binding_probe=BindingProbeKind.BACKEND_MCP_CONFIG,
    sandbox_modes=frozenset(),
    clean_mode_review=True,
    review_engine=False,
    repair_entry=RepairEntry.BLOCKS_ANY_FEEDBACK,
    tool_narrowing=ToolNarrowing.NONE,
    # RFC 0022 P2 (#4105): no per-session MCP or skill restriction is declared.
    mcp_context_narrowing=ContextNarrowing.NONE,
    skill_context_narrowing=ContextNarrowing.NONE,
    usage_source=UsageSource.UNAVAILABLE,
)

# Ground: aider runs the IMPL task message only, so local declares IMPL and
# the stage pre-flight parks every other stage as `stage_unsupported` (#3219).
# `repair_entry` is `blocks_adopted`: an adopted repair row parks, a plain
# feedback row without an adoption branch runs (#2944). Local has no MCP, so
# no binding read and no tool narrowing.
LOCAL_CAPABILITIES = HarnessCapabilities(
    harness=Harness.LOCAL,
    stages=frozenset({Stage.IMPL}),
    skills=False,
    subagents=False,
    binding_probe=BindingProbeKind.NONE,
    sandbox_modes=frozenset(),
    clean_mode_review=False,
    review_engine=False,
    repair_entry=RepairEntry.BLOCKS_ADOPTED,
    tool_narrowing=ToolNarrowing.NONE,
    # RFC 0022 P2 (#4105): local has no MCP and no skill loader.
    mcp_context_narrowing=ContextNarrowing.NONE,
    skill_context_narrowing=ContextNarrowing.NONE,
    usage_source=UsageSource.UNAVAILABLE,
)

_BY_BACKEND: dict[str, HarnessCapabilities] = {
    caps.harness.value: caps
    for caps in (
        CLAUDE_NATIVE_CAPABILITIES,
        CODEX_CAPABILITIES,
        OPENCODE_CAPABILITIES,
        LOCAL_CAPABILITIES,
    )
}


def declared_capabilities(backend: str) -> HarnessCapabilities | None:
    """Return the declaration for *backend*, or ``None`` if unrecognized."""
    return _BY_BACKEND.get(backend)
