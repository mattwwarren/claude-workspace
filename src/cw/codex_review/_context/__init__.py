"""Reviewer role selection and prompt-context assembly for the codex-review package.

The shared review pass builds role prompts from the worktree's plan, ticket
and diff plus configuration pinned to the trusted default branch. This
includes project rubrics, reviewer policy, sensitive-file manifests, built-in
reviewer specifications and their fallback policy, the Quality Gates section
of ``CLAUDE.md``, and Ruff lint settings (#3038, #3069).

A missing or blank reviewer spec at that commit falls back to the operator's
own ``~/.claude/agents/<role>.md`` rather than silently running the reviewer
with an empty ``## Agent Specification`` section. That fallback is gateable
per-repo via ``[tool.cw.codex_review].agent_spec_global_fallback`` in
``pyproject.toml`` (default enabled), and every outcome is diagnosed rather
than swallowed: :func:`_resolve_agent_spec` logs a warning when a spec is
absent everywhere, and the per-role :class:`AgentSpecStatus` it returns is
carried onto the verdict and rendered into the posted review comment.

Also owns file categorization, the small-/large-scope reviewer-selection
tables, and codex output-document parsing. Consumed by ``core`` (prompt
assembly) and ``_roles`` (doc parsing).

Package split (#2043) of the historical flat module, which had grown to 1348
lines. Eight concern submodules plus this re-export shim:

- ``_util`` — the shared optional-file read primitive.
- ``_prompt_text`` — static prompt template text and variant selection.
- ``_file_selection`` — changed-file categorization and role-selection tables.
- ``_agent_spec`` — per-role agent-spec resolution and its repo gate.
- ``_default_branch_config`` — the pinned default-branch commit the review
  configuration is read from, and the record of what the branch edited (#3038).
- ``_sensitive_files`` — sensitive-file registry parsing, matching, rendering.
- ``_repo_config`` — ``review-policy.md`` / ``CLAUDE.md`` / ruff-config reads
  and the lint-grounding block.
- ``_prompt_render`` — prompt assembly and codex output-document parsing.
- ``core`` — per-pass context loading and :func:`_prepare_review_pass`.

Names are re-exported here so ``from cw.codex_review._context import X`` keeps
working. A test that patches one of them must patch it on the submodule that
DEFINES it (``_context._agent_spec._GLOBAL_AGENTS_DIR``,
``_context.core.fetch_issue_comments``): bare-name lookups inside a submodule
read that submodule's own globals, not this shim's separate binding.
"""

from __future__ import annotations

from cw.codex_review._context._agent_spec import (
    _GLOBAL_AGENTS_DIR,
    _REVIEWER_ROLE_AGENT_FILES,
    PLAN_REVIEWER_ROLE,
    PLAN_SOUNDNESS_REVIEWER_ROLE,
    PLAN_STATION_AGENT_FILES,
    _AgentSpecResolution,
    _load_agent_spec_fallback_gate,
    _resolve_agent_spec,
)
from cw.codex_review._context._default_branch_config import (
    REVIEW_CONFIG_UNAVAILABLE_CATEGORY,
    ReviewConfigSource,
    resolve_review_config_source,
)
from cw.codex_review._context._file_selection import (
    _categorize_changed_files,
    _FileCategories,
    _select_reviewer_roles,
    is_test_path,
)
from cw.codex_review._context._prompt_render import (
    _build_reviewer_prompt,
    _parse_reviewer_document,
    _render_adjudicated_findings_block,
)
from cw.codex_review._context._prompt_text import (
    _DELTA_MODE_MARKER,
    _OUTPUT_INSTRUCTIONS,
    _select_output_instructions,
)
from cw.codex_review._context._repo_config import (
    _load_claude_md_quality_gates,
    _load_review_policy,
    _load_ruff_lint_config,
    _parse_review_policy,
    _render_lint_grounding_block,
    _RuffLintConfig,
)
from cw.codex_review._context._roster import EngineRoster, resolve_roster
from cw.codex_review._context._sensitive_files import (
    _SENSITIVE_HEADER,
    _hit_from_entry,
    _load_sensitive_hits,
    _parse_sensitive_manifest,
    _render_sensitive_block,
    _SensitiveHit,
)
from cw.codex_review._context._util import _load_optional_text
from cw.codex_review._context.core import (
    _load_finding_dispositions,
    _load_operator_comments,
    _load_pending_operator_comment_marker,
    _load_ticket_context,
    _load_voided_findings,
    _prepare_review_pass,
    _ReviewPassInputs,
)

__all__ = [
    "PLAN_REVIEWER_ROLE",
    "PLAN_SOUNDNESS_REVIEWER_ROLE",
    "PLAN_STATION_AGENT_FILES",
    "REVIEW_CONFIG_UNAVAILABLE_CATEGORY",
    "_DELTA_MODE_MARKER",
    "_GLOBAL_AGENTS_DIR",
    "_OUTPUT_INSTRUCTIONS",
    "_REVIEWER_ROLE_AGENT_FILES",
    "_SENSITIVE_HEADER",
    "EngineRoster",
    "ReviewConfigSource",
    "_AgentSpecResolution",
    "_FileCategories",
    "_ReviewPassInputs",
    "_RuffLintConfig",
    "_SensitiveHit",
    "_build_reviewer_prompt",
    "_categorize_changed_files",
    "_hit_from_entry",
    "_load_agent_spec_fallback_gate",
    "_load_claude_md_quality_gates",
    "_load_finding_dispositions",
    "_load_operator_comments",
    "_load_optional_text",
    "_load_pending_operator_comment_marker",
    "_load_review_policy",
    "_load_ruff_lint_config",
    "_load_sensitive_hits",
    "_load_ticket_context",
    "_load_voided_findings",
    "_parse_review_policy",
    "_parse_reviewer_document",
    "_parse_sensitive_manifest",
    "_prepare_review_pass",
    "_render_adjudicated_findings_block",
    "_render_lint_grounding_block",
    "_render_sensitive_block",
    "_resolve_agent_spec",
    "_select_output_instructions",
    "_select_reviewer_roles",
    "is_test_path",
    "resolve_review_config_source",
    "resolve_roster",
]
