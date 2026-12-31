"""Reviewer-prompt assembly and codex output-document parsing.

Where the static text in ``_prompt_text`` meets the per-pass material the other
submodules loaded: :func:`_build_reviewer_prompt` interleaves them into one
role's materialized prompt, and :func:`_parse_reviewer_document` reads codex's
``-o`` output back. The two per-pass finding blocks that only this assembly
needs — unresolved prior findings and the binding cross-round adjudication
ledger — are rendered here alongside it.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from cw.codex_review._context._agent_spec import TRANSITIVE_IMPACT_REVIEWER_ROLE
from cw.codex_review._context._prompt_text import (
    _ADJUDICATED_HEADER,
    _ADJUDICATED_INSTRUCTIONS,
    _BRANCH_CONTEXT_HEADER,
    _CONSTRAINTS_HEADER,
    _CONSTRAINTS_INSTRUCTIONS,
    _DECIDED_SCOPE_HEADER,
    _DECIDED_SCOPE_INSTRUCTIONS,
    _DELTA_MODE_INSTRUCTIONS,
    _MERGE_DELTA_INSTRUCTIONS,
    _TRANSITIVE_IMPACT_FRAMING,
    _codex_output_format_supplement,
    _select_output_instructions,
)
from cw.codex_review._context._sensitive_files import _render_sensitive_block
from cw.review_engine.constants import ENGINE_ROLE_PREAMBLE
from cw.review_finding_dispositions import (
    REVERSED,
    partition_enforceable_dispositions,
    split_disposition_key,
)
from cw.review_findings import ReviewerFindingsDocument, parse_reviewer_document
from cw.stage_preamble import CW_POSTS_RULE, REVIEW_SUBAGENT_POSTS_RULE

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from cw.codex_review._context._sensitive_files import _SensitiveHit
    from cw.executor_diagnostics import ExecutorName
    from cw.review_finding_dispositions import FindingDisposition
    from cw.review_findings import CapturedDiff, Finding, RejectedFinding


def _render_prior_open_findings(findings: list[Finding]) -> str:
    """Render the still-open MUST_FIX findings from earlier fix cycles (#1837).

    Informational only: a reviewer may re-report any of these if it is still
    present, but is not asked to restate a verdict on each. A finding simply
    absent from a later cycle's output is treated as resolved.
    """
    lines = [
        "## Unresolved Prior Findings",
        "MUST_FIX findings still open from earlier fix cycles in this run. "
        "Re-report any that are still present; say nothing about the ones "
        "that are not.",
    ]
    lines.extend(
        f"- **{f.file}** — {f.summary}\n  - evidence: `{f.evidence}`" for f in findings
    )
    return "\n".join(lines)


def _render_adjudicated_findings_block(
    ledger: dict[str, FindingDisposition],
) -> str | None:
    """Render the cross-round "do not re-raise" block (#1838, R4a + R5).

    ``None`` for an empty ledger, following the gated-on-non-empty convention
    :func:`~cw.codex_review._context._repo_config._render_lint_grounding_block`
    and :func:`~cw.codex_review._context._sensitive_files._render_sensitive_block`
    already use — so a pass with no adjudication history produces a
    byte-identical prompt to the pre-#1838 one.

    Distinct from :func:`_render_prior_open_findings`, its nearest sibling, on
    exactly the axis that matters: that block is *informational* ("re-report
    any that are still present"), because those findings are unresolved. This
    one is *binding*, because an operator already decided them. Collapsing the
    two would tell a reviewer to re-report a settled finding, which is the bug
    this ticket exists to fix.

    Both LIVE outcomes render: an ``ACCEPTED`` entry tells the reviewer the
    finding was upheld and needs no restating, which is as useful as knowing
    one was rejected. Only ``REJECTED`` reaches the mechanical backstop in
    ``review_finding_dispositions.suppress_adjudicated_findings``.

    A ``REVERSED`` entry (#2232) renders NOTHING, and this is the one place
    that distinction is load-bearing rather than incidental. The two matchers
    already ignore a non-``REJECTED`` record, so a reversal costs them no
    code; this block does not match, it TELLS — a rendered ``REVERSED`` line
    would read to the model as "previously adjudicated: REVERSED, do not
    re-raise", asserting a decision stands at the exact moment its whole
    point is that it no longer does. A withdrawal is the absence of a
    decision, so the reviewer hears nothing about it.

    The intro (:data:`_ADJUDICATED_INSTRUCTIONS`) names #2210's typed contest
    hatch, ``Finding.contests_adjudication``. That hatch is honoured by the
    backstop on every codex pass, but guaranteed to keep a finding blocking
    only on the codex single-pass lane and fix-loop cycle 0 — on later cycles
    ``_admit_new_must_fix`` diverts an out-of-delta contest to the debt ledger
    without reading it. The per-entry lines are unchanged.

    **Provenance-gated (#2210 round 2).** This block is an *application*
    surface, not a display one: it tells the reviewer the decision is BINDING,
    so an entry reaching it suppresses the finding through the model whether
    or not the mechanical backstop ever sees it. It therefore renders only
    what :func:`~cw.review_finding_dispositions.partition_enforceable_dispositions`
    admits, and a ledger with nothing enforceable in it renders nothing at
    all. The WARNING for each refused record is emitted once per pass by
    ``suppress_adjudicated_findings``, not here.
    """
    enforceable, _refused = partition_enforceable_dispositions(ledger)
    live = {
        key: entry for key, entry in enforceable.items() if entry.outcome != REVERSED
    }
    if not live:
        return None
    lines = [_ADJUDICATED_HEADER, _ADJUDICATED_INSTRUCTIONS]
    for key, entry in sorted(live.items()):
        file, summary = split_disposition_key(key)
        rationale = f" ({entry.rationale})" if entry.rationale else ""
        lines.append(
            f"- **{file}** — {summary} — previously adjudicated: "
            f"{entry.outcome}, do not re-raise unless the code at this "
            f"location changed{rationale}"
        )
    return "\n".join(lines)


#: The two ``"\n\n"`` separators the branch-context section adds to a prompt.
_SECTION_SEPARATORS = 4
#: The ``"\n\n"`` separator before each per-file entry of that section.
_ENTRY_SEPARATOR = 2


def _branch_context_entry(path: str, text: str) -> str:
    return f"### {path}\n{text}"


def branch_context_overhead() -> int:
    """The chars a non-empty branch-context section costs beyond its entries.

    The resolution-round instructions, the section heading and their
    separators; :mod:`cw.codex_review._shard` adds it to the per-shard
    overhead (#2980).
    """
    return (
        len(_MERGE_DELTA_INSTRUCTIONS)
        + len(_BRANCH_CONTEXT_HEADER)
        + _SECTION_SEPARATORS
    )


def branch_context_cost(path: str, text: str) -> int:
    """The chars *path*'s branch-context entry adds to a prompt (#2980)."""
    return len(_branch_context_entry(path, text)) + _ENTRY_SEPARATOR


def _branch_context_section(
    changed_files: Sequence[str], branch_context: Mapping[str, str]
) -> list[str]:
    """The resolution instructions and branch hunks for *changed_files* (#2980).

    Only the files in this prompt's own *changed_files* (one shard's, when
    sharded) are rendered, in that order. ``[]`` when none has context, so a
    prompt without a resolution is byte-identical.
    """
    entries = [
        _branch_context_entry(path, branch_context[path])
        for path in changed_files
        if path in branch_context
    ]
    if not entries:
        return []
    return [
        _MERGE_DELTA_INSTRUCTIONS,
        "\n\n".join([_BRANCH_CONTEXT_HEADER, *entries]),
    ]


def _role_framing(role: str) -> str | None:
    """The role-keyed responsibility block, or ``None`` for every other role.

    Only the Transitive Impact role (#2086) carries one: it runs on the
    SysAdmin spec, so without this block it would not be a distinct lane.
    A sibling of ``_codex_output_format_supplement`` rather than an overload
    of it, which is about unreachable doc references. Every other role's
    prompt is byte-unchanged.
    """
    if role != TRANSITIVE_IMPACT_REVIEWER_ROLE:
        return None
    return _TRANSITIVE_IMPACT_FRAMING.format(role=role)


def _build_reviewer_prompt(
    role: str,
    *,
    agent_spec_text: str,
    diff: CapturedDiff,
    changed_files: Iterable[str],
    plan_text: str | None,
    ticket_text: str | None,
    project_rubrics: str | None,
    repo_policy_section: str | None,
    sensitive_hits: list[_SensitiveHit],
    lint_grounding: str | None = None,
    operator_comments_text: str | None = None,
    pending_operator_comment: bool = False,
    prior_open_findings: list[Finding] | None = None,
    delta_mode: bool = False,
    adjudicated_findings: dict[str, FindingDisposition] | None = None,
    backend: ExecutorName = "codex",
    branch_context: Mapping[str, str] | None = None,
    operator_constraints_text: str | None = None,
    decided_scope_text: str | None = None,
    plan_obligations_text: str | None = None,
    subagent: bool = False,
) -> str:
    """Materialize one reviewer's full prompt, inlining every needed section.

    *lint_grounding* (#1744) is the rendered repo-lint-configuration block —
    the repo's ruff opt-outs and complexity thresholds — so reviewers stop
    raising MUST_FIX findings against rules the repo has explicitly ignored.

    *operator_comments_text* (#1730) is the live-fetched ticket comment thread,
    and *pending_operator_comment* the per-arrival marker saying this REVIEW
    re-entry followed a regress. When the marker is set, the comments section
    is prefixed with a banner saying to read them first and that a comment
    settles no finding: only the row's settled findings bind (#4654). Same
    safe-default convention again.

    *prior_open_findings* and *delta_mode* (#1837) are the fix-loop re-review
    pair: the MUST_FIX findings still open from earlier cycles, and the flag
    saying the inlined diff is a delta rather than the whole pull request.
    Both default off, so cycle 0's prompt is byte-identical to before.

    *adjudicated_findings* (#1838) is the cross-round adjudication ledger — the
    findings an operator already settled, which the reviewer is told outright
    not to re-raise. Same safe-default convention as every kwarg above: ``None``
    (or an empty ledger) leaves the prompt byte-identical to the pre-#1838 one.

    *backend* (#2808) names the reviewer backend the prompt is for:
    ``"claude"`` closes the prompt with the Claude output instructions (its
    ``--json-schema`` channel and Read/Grep/Glob tools). Defaults to ``"codex"``.

    *branch_context* (#2980) is the conflict-resolution round's per-file
    branch hunks: after the diff come the resolution instructions and the hunks of
    the files in *changed_files* only. ``None`` or empty leaves the prompt
    byte-identical.

    *operator_constraints_text* (#2964) is the rendered row entries the
    operator recorded with ``cw review constrain``, placed after the ticket
    context and before the comment thread. Same safe-default convention:
    ``None`` or empty leaves the prompt byte-identical.

    *decided_scope_text* (#2984) is the rendered plan-derived row entries,
    placed right after the operator constraints as ``## Decided Scope``:
    choices made on purpose, with the ``contests_decision`` rule. Same
    safe-default convention.

    *plan_obligations_text* (#4255) is the rendered plan findings still open on
    the ticket (or the line saying the list could not be read), placed right
    after the approved plan as ``## Open Plan Obligations``. Same safe-default
    convention: ``None`` or empty leaves the prompt byte-identical.

    *subagent* (#4603) writes the prompt for a reviewer subagent of a one-turn
    review session: see :func:`_delivery_parts`.
    """
    changed = list(changed_files)
    parts = [
        f"# Reviewer Role: {role}",
        f"## Agent Specification\n{agent_spec_text}",
    ]
    supplement = _codex_output_format_supplement(role)
    if supplement:
        parts.append(supplement)
    framing = _role_framing(role)
    if framing:
        parts.append(framing)
    if ticket_text:
        parts.append(f"## Ticket Context\n{ticket_text}")
    parts.extend(_row_constraint_parts(operator_constraints_text, decided_scope_text))
    if operator_comments_text:
        banner = (
            "## Pending Operator Send-Back (#1730)\nThis REVIEW re-entry"
            " follows a regress or requeue. Read the comments below before"
            " finalizing findings. A comment settles no finding: only the"
            " findings listed as previously adjudicated are settled.\n\n"
            if pending_operator_comment
            else ""
        )
        parts.append(
            "## Ticket Comments (live-fetched, chronological)\n"
            + banner
            + operator_comments_text
        )
    parts.extend(_plan_parts(plan_text, plan_obligations_text))
    if project_rubrics:
        parts.append(f"## Project Rubrics\n{project_rubrics}")
    if repo_policy_section:
        parts.append(f"## Repo Policy for {role}\n{repo_policy_section}")
    if lint_grounding:
        parts.append(f"## Repo Lint Configuration\n{lint_grounding}")
    if sensitive_hits:
        parts.append(_render_sensitive_block(sensitive_hits))
    if adjudicated_findings:
        parts.append(_render_adjudicated_findings_block(adjudicated_findings) or "")
    if prior_open_findings:
        parts.append(_render_prior_open_findings(prior_open_findings))
    parts.append("## Changed Files\n" + "\n".join(changed))
    parts.append(f"## Diff\n{diff.text}")
    parts.extend(_branch_context_section(changed, branch_context or {}))
    parts.extend(_delivery_parts(backend, agent_spec_text, subagent=subagent))
    if delta_mode:
        parts.append(_DELTA_MODE_INSTRUCTIONS)
    return "\n\n".join(parts)


def _delivery_parts(
    backend: ExecutorName, agent_spec_text: str, *, subagent: bool
) -> list[str]:
    """The posting rule, if any, then how to return the document.

    A *subagent* (#4603) answers the session that spawned it, which also posts.
    Otherwise only a codex turn has cw post for it (#4594), and an engine role's
    preamble already forbids posting.
    """
    if subagent:
        return [
            REVIEW_SUBAGENT_POSTS_RULE,
            _select_output_instructions(backend, subagent=True),
        ]
    parts: list[str] = []
    if backend == "codex" and not agent_spec_text.startswith(ENGINE_ROLE_PREAMBLE):
        parts.append(CW_POSTS_RULE)
    parts.append(_select_output_instructions(backend))
    return parts


def _plan_parts(plan_text: str | None, plan_obligations_text: str | None) -> list[str]:
    """The approved plan then the open plan obligations (#4255).

    Each section appears only when its text is non-empty; the obligations are
    not nested under the plan, so a review with no plan file still carries them.
    """
    parts: list[str] = []
    if plan_text:
        parts.append(f"## Approved Plan\n{plan_text}")
    if plan_obligations_text:
        parts.append(f"## Open Plan Obligations\n{plan_obligations_text}")
    return parts


def _row_constraint_parts(
    operator_constraints_text: str | None, decided_scope_text: str | None
) -> list[str]:
    """The row's binding-constraints then decided-scope sections (#2964, #2984).

    Each section appears only when its text is non-empty.
    """
    parts: list[str] = []
    if operator_constraints_text:
        parts.append(
            f"{_CONSTRAINTS_HEADER}\n{_CONSTRAINTS_INSTRUCTIONS}\n\n"
            f"{operator_constraints_text}"
        )
    if decided_scope_text:
        parts.append(
            f"{_DECIDED_SCOPE_HEADER}\n{_DECIDED_SCOPE_INSTRUCTIONS}\n\n"
            f"{decided_scope_text}"
        )
    return parts


def _render_role_prompts(
    diff: CapturedDiff,
    changed_files: Sequence[str],
    *,
    roles: Sequence[str],
    agent_specs: Mapping[str, str],
    repo_policy: Mapping[str, str],
    plan_text: str | None,
    ticket_text: str | None,
    project_rubrics: str | None,
    sensitive_hits: list[_SensitiveHit],
    lint_grounding: str | None,
    operator_comments_text: str | None,
    pending_operator_comment: bool,
    prior_open_findings: list[Finding] | None,
    delta_mode: bool,
    adjudicated_findings: dict[str, FindingDisposition],
    backend: ExecutorName,
    operator_constraints_text: str | None,
    branch_context: Mapping[str, str] | None = None,
    decided_scope_text: str | None = None,
    plan_obligations_text: str | None = None,
    subagent: bool = False,
) -> dict[str, str]:
    """Every role's prompt over *diff* and *changed_files* (#2864).

    ``_prepare_review_pass`` binds everything but the two diff arguments once,
    so a sharded review round re-renders each role's prompt over one shard of
    the diff with the roster, agent specs and sensitive hits of the whole diff.
    Rendered over the whole diff it is the pass's ``prompts_by_role``.
    """
    return {
        role: _build_reviewer_prompt(
            role,
            agent_spec_text=agent_specs[role],
            diff=diff,
            changed_files=changed_files,
            plan_text=plan_text,
            ticket_text=ticket_text,
            project_rubrics=project_rubrics,
            repo_policy_section=repo_policy.get(role),
            sensitive_hits=sensitive_hits,
            lint_grounding=lint_grounding,
            operator_comments_text=operator_comments_text,
            pending_operator_comment=pending_operator_comment,
            prior_open_findings=prior_open_findings,
            delta_mode=delta_mode,
            adjudicated_findings=adjudicated_findings,
            backend=backend,
            branch_context=branch_context,
            operator_constraints_text=operator_constraints_text,
            decided_scope_text=decided_scope_text,
            plan_obligations_text=plan_obligations_text,
            subagent=subagent,
        )
        for role in roles
    }


def _parse_reviewer_document(
    output_file_content: str | None,
) -> tuple[ReviewerFindingsDocument, list[RejectedFinding]] | None:
    """Parse codex's ``-o`` output into a document, failing closed to ``None``.

    Returns ``(document, rejected)`` since #2029, where ``rejected`` holds the
    ``findings[]`` items that could not become a :class:`Finding`. ``None`` now
    means only what it says on the tin — no output at all, undecodable JSON, or
    a STRUCTURAL schema failure that survived the per-finding rescue. A single
    bad finding no longer costs the role its entire document (and, downstream,
    a ``CODEX_REVIEW_UNPARSEABLE`` park over findings that were perfectly fine).
    """
    if output_file_content is None:
        return None
    try:
        data = json.loads(output_file_content)
    except json.JSONDecodeError:
        return None
    try:
        return parse_reviewer_document(data)
    except ValueError:
        return None
