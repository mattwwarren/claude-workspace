"""Native reviewer recovery brief and aggregate-only retry accounting."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.models.usage import UsageState
from cw.usage_attribution import build_attribution

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from cw.models import Session


def retry_brief(
    *, role: str, head: str, basis: str, completed_roles: tuple[str, ...]
) -> str:
    """Coordinator instructions for one explicitly reopened native loop role."""
    return f"""Recover only {role} after a recorded protocol failure.
Keep {len(completed_roles)} completed peers and all open findings in
.cw/review-findings/ and .cw/review-convergence.json. Consult them as data
for adjudication. Never use a peer's verdict to answer for this role.
Reconcile with cw review workspace reconcile. Stop on errors, drift, a dirty
tree, or any pending set other than this role. Verify the pinned scope
git diff {basis}...{head} and the current branch head before dispatch.

Keep repository instructions and the matching .claude/agents/ specification.
Use .claude/commands/auto-dev-review.md by contract tag. Read
review.no-plan through review.base-branch-resolution for prerequisites and
review.persist-and-reconcile-each-reviewer through review.frame-missing-re-prompt
for the original mandatory dispatch and output rules. Include the inlined
review diff, live ticket decisions, plan constraints, applicable prior findings,
default-branch extensions and verbatim shared-worktree rule. Reuse verified
context already loaded. For large diffs or special role routing also read
review.round-workspace-bookkeeping. For missing inputs, ambiguous scope or
other exceptions return to the full stage instructions before acting.

Run one fresh read-only reviewer under the original role and permissions.
Require <<<REVIEW_FINDINGS ... REVIEW_FINDINGS>>> with reviewer_role, status,
nonempty detail and findings per review.output-contract. Persist the document
or failure immediately. Never synthesize a verdict or retry another malformed
frame. Reconcile and stop on any failure or degradation. Return to Checkpoint
3a with every finding, original friction and both tree checks. Do not skip
adjudication, clean-mode gates or separate independent confirmation."""


def measure_retry(
    *,
    components: Mapping[str, str | None],
    sessions: Sequence[Session],
    launches: int,
    valid: bool,
) -> dict[str, object]:
    """Measure one isolated retry from its parent session snapshots.

    Supply one latest snapshot per parent. Children are counted exclusively
    via subagents. Session, stage and queue rollups overlap, so only per-model
    fields are summed. Component labels must be static source categories.
    """
    parents = {(s.client, s.id): s for s in sessions}
    usage = [s.usage for s in parents.values() if s.usage is not None]
    totals = [
        model
        for record in usage
        for model in (*record.by_model.values(), *record.subagents.values())
    ]
    attribution = build_attribution(list(parents.values())).total
    sizes = {
        name: len(value.encode("utf-8")) if value is not None else None
        for name, value in components.items()
    }
    return {
        "prompt_bytes": sizes,
        "known_bytes": sum(size for size in sizes.values() if size is not None),
        "role_launches": launches,
        "output_valid": valid,
        "usage_complete": bool(totals)
        and len(parents) == len(usage)
        and all(record.state == UsageState.RECORDED for record in usage),
        "observed": {
            "turns": sum(t.turns for t in totals),
            "input": sum(t.input_tokens for t in totals),
            "cache_reads": sum(t.cached_input_tokens for t in totals),
            "cache_writes": sum(t.cache_write_input_tokens for t in totals),
            "output": sum(t.output_tokens for t in totals),
        }
        if totals
        else None,
        "estimated_claude_input_equivalents": attribution.cost_units,
    }
