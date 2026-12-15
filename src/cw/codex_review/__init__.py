"""Prompt-driven codex reviewer orchestration for CodexExecutor (#1236).

Replaces the single ``codex exec review`` subprocess call with a per-reviewer-
role loop of generic ``codex exec`` calls, each fed a materialized prompt over
stdin and validated through the executor-neutral ``review_findings`` library
(#1237). ``executor.py``'s Step 3 shrinks to a thin delegation into
:func:`run_review`.

Every reviewer input — the authoritative agent spec, the diff, the plan/ticket
context, project rubrics, per-reviewer policy, and sensitive-file hits — is read
by ``cw`` and inlined into the prompt, unconditionally: that is what makes a
review pass reproducible rather than dependent on where ``.claude/*`` lives.

Whether codex can read anything *beyond* the inlined material is a property of
the runtime, not a constant. A snap-confined install cannot reach ``bwrap`` and
fails closed; a non-snap install on the same machine reads the worktree fine
(#1709). ``_capability`` probes which one is live and the reviewer prompt is
selected to match, so a capable runtime is never told it has no filesystem
access.

This package was split out of a single module; the public import surface
(``from cw.codex_review import X``) is preserved here via re-exports.
Submodules:

- ``_audit_events`` — ``codex exec --json`` JSONL event-stream parsing.
- ``_capability`` — the filesystem-capability probe and its on-disk,
  fingerprint-keyed, no-TTL cache.
- ``_const`` — reason vocabulary, transient-failure set, and category mapping.
- ``_diff`` — unified-diff capture and parsing.
- ``_context`` — reviewer selection and prompt-context assembly (+ doc parsing),
  including ``_prepare_review_pass``. A package since #2043.
- ``_roles`` — per-role codex execution and failure classification.
- ``_shard`` / ``_shard_run`` — splitting a diff over the prompt limit into
  shards, and running and merging a sharded round (#2864).
- ``_verdict`` — verdict synthesis and review-comment rendering. A package
  since #2043.
- ``core`` — ``run_review`` orchestration, and ``run_prepared_roles``, the
  shard-or-not role run it shares with the fix loop's re-review (#2877).
"""

from __future__ import annotations

from cw.codex_review._audit_events import (
    _EXPECTED_REVIEWER_ITEM_TYPES,
    _extract_failure_message,
    _extract_terminal_error_message,
    _parse_codex_audit_events,
)
from cw.codex_review._capability import (
    _CodexFilesystemCapability,
    _CodexFingerprint,
    _probe_filesystem_capability,
    _reset_filesystem_capability_cache,
)
from cw.codex_review._const import (
    _AUDIT_ARGV_FLAGS,
    _CATEGORY_TO_REASON,
    _CODEX_FINALIZE_BLOCKED_NEXT_ACTIONS,
    _CODEX_IMPL_BLOCKED_NEXT_ACTIONS,
    _CODEX_PLAN_BLOCKED_NEXT_ACTIONS,
    _CODEX_REVIEW_BLOCKED_NEXT_ACTIONS,
    _COMMAND_NOT_FOUND_RETURNCODE,
    _MIN_ROLE_TIMEOUT_SECONDS,
    _TRANSIENT_FAILURE_REASONS,
    BACKEND_DOWN_REASONS,
    CODEX_BUDGET_EXHAUSTED,
    CODEX_CONVERGENCE_LEDGER_ERROR,
    CODEX_ERROR,
    CODEX_FIX_CONSTRAINT_VIOLATION,
    CODEX_FIX_DIRTY_START,
    CODEX_FIX_GATE_FAILED,
    CODEX_FIX_GROWTH_BUDGET,
    CODEX_FIX_HOOK_FAILED,
    CODEX_FIX_LOOP_GROWTH_GUARD_KEY,
    CODEX_FIX_REVERTED_BRANCH,
    CODEX_FIX_SCOPE_DRIFT,
    CODEX_FIX_SCOPE_VIOLATION,
    CODEX_INPUT_TOO_LARGE,
    CODEX_MAX_PROMPT_CHARS,
    CODEX_MODEL_CAPACITY,
    CODEX_MUST_FIX_FINDINGS,
    CODEX_MUST_FIX_MECHANICALLY_REJECTED,
    CODEX_REVIEW_PARTIAL,
    CODEX_REVIEW_UNPARSEABLE,
    CODEX_REVIEW_WORKTREE_MUTATED,
    CODEX_REVIEWER_FAILURE_DISCARDED_FINDINGS,
    CODEX_REVIEWER_LABEL,
    CODEX_TIMEOUT,
    CODEX_UNPUSHED_AT_EXIT,
    CODEX_USAGE_LIMIT,
    FIX_CYCLE_COMMIT_PREFIX,
    FIX_LOOP_DIVERGING,
    INPUT_SIZES_PATTERN,
    STAGE1_PLAN,
    STAGE2_IMPL,
    STAGE3_REVIEW,
    STAGE4A_MERGE_GATE,
    STAGE4B_PR_CREATE,
    STAGE5_POST_CREATE,
    _exec_policy_argv,
    format_input_sizes,
)
from cw.codex_review._context import (
    _GLOBAL_AGENTS_DIR,
    _OUTPUT_INSTRUCTIONS,
    _OUTPUT_INSTRUCTIONS_CAPABLE,
    _OUTPUT_INSTRUCTIONS_INLINED_ONLY,
    _REVIEWER_ROLE_AGENT_FILES,
    _SENSITIVE_HEADER,
    PLAN_REVIEWER_ROLE,
    PLAN_SOUNDNESS_REVIEWER_ROLE,
    PLAN_STATION_AGENT_FILES,
    REVIEW_CONFIG_UNAVAILABLE_CATEGORY,
    ReviewConfigSource,
    _AgentSpecResolution,
    _build_reviewer_prompt,
    _categorize_changed_files,
    _FileCategories,
    _hit_from_entry,
    _load_agent_spec_fallback_gate,
    _load_claude_md_quality_gates,
    _load_optional_text,
    _load_review_policy,
    _load_ruff_lint_config,
    _load_sensitive_hits,
    _load_ticket_context,
    _parse_review_policy,
    _parse_reviewer_document,
    _parse_sensitive_manifest,
    _prepare_review_pass,
    _render_lint_grounding_block,
    _render_sensitive_block,
    _resolve_agent_spec,
    _ReviewPassInputs,
    _RuffLintConfig,
    _select_output_instructions,
    _select_reviewer_roles,
    _SensitiveHit,
    is_test_path,
    resolve_review_config_source,
)
from cw.codex_review._diff import (
    _DIFF_GIT_HEADER_RE,
    _HUNK_RE,
    _branch_diff_totals,
    _capture_delta_diff,
    _capture_diff,
    _capture_head_sha,
    _measure_large_diff,
    _parse_hunk_new_start,
    _parse_unified_diff,
)
from cw.codex_review._role_persist import (
    _persist_codex_role_diagnostics,
    _persist_codex_role_document,
)
from cw.codex_review._roles import (
    _FLAG_REJECTION_MARKERS,
    _TERMINAL_EVENTS,
    _build_generic_codex_argv,
    _classify_codex_failure,
    _classify_codex_output_failure,
    _codex_scratch_dir,
    _is_audit_flag_rejection,
    _reasoning_effort_argv,
    _run_codex_role,
    _slug,
    run_codex_roles,
)
from cw.codex_review._shard import INPUT_TOO_LARGE_CAUSE, ReviewInputTooLargeError
from cw.codex_review._turn_errors import (
    TurnFailure,
    _classify_turn_failure,
    _is_codex_usage_limit_error,
    _is_model_capacity_error,
    _terminal_message_detail,
)
from cw.codex_review._verdict import (
    _CONFIDENCE_ANNOTATION,
    _format_failures_detail,
    _render_findings,
    make_codex_blocked,
    render_verdict_comment,
    synthesize_codex_review_result,
)
from cw.codex_review.core import run_prepared_roles, run_review

__all__ = [
    "BACKEND_DOWN_REASONS",
    "CODEX_BUDGET_EXHAUSTED",
    "CODEX_CONVERGENCE_LEDGER_ERROR",
    "CODEX_ERROR",
    "CODEX_FIX_CONSTRAINT_VIOLATION",
    "CODEX_FIX_DIRTY_START",
    "CODEX_FIX_GATE_FAILED",
    "CODEX_FIX_GROWTH_BUDGET",
    "CODEX_FIX_HOOK_FAILED",
    "CODEX_FIX_LOOP_GROWTH_GUARD_KEY",
    "CODEX_FIX_REVERTED_BRANCH",
    "CODEX_FIX_SCOPE_DRIFT",
    "CODEX_FIX_SCOPE_VIOLATION",
    "CODEX_INPUT_TOO_LARGE",
    "CODEX_MAX_PROMPT_CHARS",
    "CODEX_MODEL_CAPACITY",
    "CODEX_MUST_FIX_FINDINGS",
    "CODEX_MUST_FIX_MECHANICALLY_REJECTED",
    "CODEX_REVIEWER_FAILURE_DISCARDED_FINDINGS",
    "CODEX_REVIEWER_LABEL",
    "CODEX_REVIEW_PARTIAL",
    "CODEX_REVIEW_UNPARSEABLE",
    "CODEX_REVIEW_WORKTREE_MUTATED",
    "CODEX_TIMEOUT",
    "CODEX_UNPUSHED_AT_EXIT",
    "CODEX_USAGE_LIMIT",
    "FIX_CYCLE_COMMIT_PREFIX",
    "FIX_LOOP_DIVERGING",
    "INPUT_SIZES_PATTERN",
    "INPUT_TOO_LARGE_CAUSE",
    "PLAN_REVIEWER_ROLE",
    "PLAN_SOUNDNESS_REVIEWER_ROLE",
    "PLAN_STATION_AGENT_FILES",
    "REVIEW_CONFIG_UNAVAILABLE_CATEGORY",
    "STAGE1_PLAN",
    "STAGE2_IMPL",
    "STAGE3_REVIEW",
    "STAGE4A_MERGE_GATE",
    "STAGE4B_PR_CREATE",
    "STAGE5_POST_CREATE",
    "_AUDIT_ARGV_FLAGS",
    "_CATEGORY_TO_REASON",
    "_CODEX_FINALIZE_BLOCKED_NEXT_ACTIONS",
    "_CODEX_IMPL_BLOCKED_NEXT_ACTIONS",
    "_CODEX_PLAN_BLOCKED_NEXT_ACTIONS",
    "_CODEX_REVIEW_BLOCKED_NEXT_ACTIONS",
    "_COMMAND_NOT_FOUND_RETURNCODE",
    "_CONFIDENCE_ANNOTATION",
    "_DIFF_GIT_HEADER_RE",
    "_EXPECTED_REVIEWER_ITEM_TYPES",
    "_FLAG_REJECTION_MARKERS",
    "_GLOBAL_AGENTS_DIR",
    "_HUNK_RE",
    "_MIN_ROLE_TIMEOUT_SECONDS",
    "_OUTPUT_INSTRUCTIONS",
    "_OUTPUT_INSTRUCTIONS_CAPABLE",
    "_OUTPUT_INSTRUCTIONS_INLINED_ONLY",
    "_REVIEWER_ROLE_AGENT_FILES",
    "_SENSITIVE_HEADER",
    "_TERMINAL_EVENTS",
    "_TRANSIENT_FAILURE_REASONS",
    "ReviewConfigSource",
    "ReviewInputTooLargeError",
    "TurnFailure",
    "_AgentSpecResolution",
    "_CodexFilesystemCapability",
    "_CodexFingerprint",
    "_FileCategories",
    "_ReviewPassInputs",
    "_RuffLintConfig",
    "_SensitiveHit",
    "_branch_diff_totals",
    "_build_generic_codex_argv",
    "_build_reviewer_prompt",
    "_capture_delta_diff",
    "_capture_diff",
    "_capture_head_sha",
    "_categorize_changed_files",
    "_classify_codex_failure",
    "_classify_codex_output_failure",
    "_classify_turn_failure",
    "_codex_scratch_dir",
    "_exec_policy_argv",
    "_extract_failure_message",
    "_extract_terminal_error_message",
    "_format_failures_detail",
    "_hit_from_entry",
    "_is_audit_flag_rejection",
    "_is_codex_usage_limit_error",
    "_is_model_capacity_error",
    "_load_agent_spec_fallback_gate",
    "_load_claude_md_quality_gates",
    "_load_optional_text",
    "_load_review_policy",
    "_load_ruff_lint_config",
    "_load_sensitive_hits",
    "_load_ticket_context",
    "_measure_large_diff",
    "_parse_codex_audit_events",
    "_parse_hunk_new_start",
    "_parse_review_policy",
    "_parse_reviewer_document",
    "_parse_sensitive_manifest",
    "_parse_unified_diff",
    "_persist_codex_role_diagnostics",
    "_persist_codex_role_document",
    "_prepare_review_pass",
    "_probe_filesystem_capability",
    "_reasoning_effort_argv",
    "_render_findings",
    "_render_lint_grounding_block",
    "_render_sensitive_block",
    "_reset_filesystem_capability_cache",
    "_resolve_agent_spec",
    "_run_codex_role",
    "_select_output_instructions",
    "_select_reviewer_roles",
    "_slug",
    "_terminal_message_detail",
    "format_input_sizes",
    "is_test_path",
    "make_codex_blocked",
    "render_verdict_comment",
    "resolve_review_config_source",
    "run_codex_roles",
    "run_prepared_roles",
    "run_review",
    "synthesize_codex_review_result",
]
