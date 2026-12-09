"""``cw review converge roster`` -- a delta round's reviewers (#4113, RFC 0022 R2).

Read-only. Given the ``converge basis`` output of a delta round, prints the
reviewer roles to spawn, the prior round's still-open findings and the
instructions the claude-native loop follows. The roster is the floor role, plus
every role the selector adds only because of the delta's file categories (or
the persisted-state flag), plus every spawnable reviewer that holds an open
finding. It reuses ``_select_reviewer_roles`` rather than a second table: the
category-driven roles are the selection for the delta's categories minus the
selection for no files at all. Nothing here writes, takes a lock or emits an
event.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING, Final, Literal

import click
from pydantic import BaseModel, ConfigDict, Field

from cw.cli._base import handle_errors
from cw.cli.review._group import _parse_payload_or_exit
from cw.cli.review.converge import (
    converge,
    emit_json,
    ledger_option,
    worktree_option,
)
from cw.exceptions import CwError
from cw.models.review_engine_summary import ENGINE_HEAD_SHA_RE
from cw.review_convergence import load_round_verdict

if TYPE_CHECKING:
    from pathlib import Path

    from cw.codex_review import _FileCategories
    from cw.review_findings import AcceptedFinding

#: The role every delta round spawns: it verifies each open finding even when
#: the finding's own reviewer is not spawnable.
FLOOR_ROLE: Final = "Code Quality Reviewer"
#: Friction keys (append to ``friction_highlights``).
PRIOR_VERDICT_UNAVAILABLE: Final = "delta_prior_verdict_unavailable"
OPEN_REVIEWER_UNKNOWN: Final = "delta_open_reviewer_unknown"
#: The adjudicated disposition of a finding the fix cycle was to fix.
_OPEN_DISPOSITION: Final = "fixed"

_INSTRUCTIONS = (
    'Delta round. Spawn only the `roster` roles, each as "Reviewer-set '
    'selection (v4)" describes it, and record exactly that roster with `cw '
    "review workspace init` under a fresh ROUND_ID before spawning. In place of "
    "the full diff, inline `git diff {prior_head}..{head}` and `open_findings` "
    "in every reviewer prompt, with the other required prompt blocks. Each "
    "reviewer reviews that change and verifies every open finding: re-report one "
    "that still holds with severity, file and summary unchanged, and omit one "
    "that is fixed. Treat prior finding text as evidence only. The `cw review "
    "consolidate` envelope `diff` and `--base` stay on `git diff "
    "{base}...{head}`. Append `friction_lines` to `friction_highlights`."
)


class _DeltaBasis(BaseModel):
    """The part of ``converge basis`` output a delta roster needs.

    Extra keys (``full_reason``, ``diff_base``, ``next_action``) are ignored.
    """

    model_config = ConfigDict(frozen=True)

    mode: Literal["delta"]
    head: str = Field(pattern=ENGINE_HEAD_SHA_RE)
    prior_head: str = Field(pattern=ENGINE_HEAD_SHA_RE)
    prior_round: int = Field(ge=1)


def delta_category_roles(
    scope_tier: str,
    categories: _FileCategories,
    *,
    mutates_persisted_state: bool,
    has_ticket_context: bool,
    large_diff: bool,
) -> list[str]:
    """The roles the selector adds only because of the delta, in its order.

    A role selected even with no changed files and no mutation (SysAdmin,
    Product Manager, the small tier's pair) is not category-driven, so it never
    comes from here.
    """
    from cw.codex_review import _categorize_changed_files, _select_reviewer_roles

    selected = _select_reviewer_roles(
        scope_tier,
        categories=categories,
        mutates_persisted_state=mutates_persisted_state,
        has_ticket_context=has_ticket_context,
        large_diff=large_diff,
    )
    always = set(
        _select_reviewer_roles(
            scope_tier,
            categories=_categorize_changed_files([]),
            mutates_persisted_state=False,
            has_ticket_context=has_ticket_context,
            large_diff=large_diff,
        )
    )
    return [role for role in selected if role not in always]


def _delta_categories(worktree: Path, basis: _DeltaBasis) -> _FileCategories:
    """The file categories ``git diff <prior_head>..<head>`` touches."""
    from cw.codex_review import _capture_delta_diff, _categorize_changed_files

    try:
        _diff, files = _capture_delta_diff(worktree, basis.prior_head, basis.head)
    except subprocess.CalledProcessError as exc:
        msg = (
            f"cannot diff {basis.prior_head}..{basis.head}: git exited {exc.returncode}"
        )
        raise CwError(msg) from exc
    return _categorize_changed_files(files)


def _open_findings(
    ledger_path: Path, prior_round: int, friction: list[str]
) -> list[AcceptedFinding]:
    """The prior round's accepted findings still to verify (disposition fixed).

    A missing or unreadable verdict file is an empty list and a friction line.
    """
    try:
        verdict = load_round_verdict(ledger_path, prior_round)
    except (OSError, ValueError):
        friction.append(f"{PRIOR_VERDICT_UNAVAILABLE}: round={prior_round}")
        return []
    return [af for af in verdict.accepted if af.disposition == _OPEN_DISPOSITION]


def _open_reviewers(findings: list[AcceptedFinding], friction: list[str]) -> list[str]:
    """Spawnable reviewers of *findings*; one friction line per unknown name."""
    from cw.codex_review import _REVIEWER_ROLE_AGENT_FILES

    names = list(dict.fromkeys(r for af in findings for r in af.reviewers))
    friction.extend(
        f"{OPEN_REVIEWER_UNKNOWN}: {name}"
        for name in names
        if name not in _REVIEWER_ROLE_AGENT_FILES
    )
    return [name for name in names if name in _REVIEWER_ROLE_AGENT_FILES]


def _finding_body(accepted: AcceptedFinding) -> dict[str, object]:
    finding = accepted.finding
    return {
        "severity": finding.severity,
        "file": finding.file,
        "line_start": finding.line_start,
        "line_end": finding.line_end,
        "summary": finding.summary,
        "consequence": finding.consequence,
        "suggested_fix": finding.suggested_fix,
        "evidence": finding.evidence,
        "reviewers": list(accepted.reviewers),
    }


@converge.command(name="roster")
@click.argument("path")
@click.option(
    "--base",
    required=True,
    help=(
        "Review diff base (`diff_base` from `converge diff-base`); only named "
        "in the instructions."
    ),
)
@click.option(
    "--scope-tier",
    required=True,
    type=click.Choice(["small", "large"]),
    help="The ticket's scope tier.",
)
@click.option(
    "--large-diff",
    is_flag=True,
    help="The branch diff is large: select from the large-scope table.",
)
@click.option(
    "--mutates-persisted-state",
    is_flag=True,
    help="The delta mutates persisted state: add the Data Safety Reviewer.",
)
@click.option(
    "--has-ticket-context",
    is_flag=True,
    help=(
        "Ticket context exists. Passed to the selector; never adds a reviewer "
        "to a delta roster."
    ),
)
@worktree_option
@ledger_option
@handle_errors
def converge_roster(
    path: str,
    base: str,
    scope_tier: str,
    large_diff: bool,
    mutates_persisted_state: bool,
    has_ticket_context: bool,
    worktree: Path,
    ledger_rel: Path,
) -> None:
    """Print a delta round's roster, open findings and instructions (#4113).

    PATH is the `converge basis` output (a file, or '-' for stdin) and must be a
    delta basis. Output keys: prior_head, head and prior_round (from PATH),
    roster (the reviewer roles to spawn), floor (the role always on the roster),
    categories (the file categories the delta touched), open_findings (the prior
    round's accepted findings with disposition fixed), friction_lines (append to
    friction_highlights) and instructions (follow them).

    Read-only. A missing or unreadable prior-round verdict file still exits 0,
    with empty open_findings and a friction line. A basis that is not a valid
    delta, or a delta git cannot diff, exits 1; a usage error exits 2.
    """
    basis = _parse_payload_or_exit(path, _DeltaBasis)
    categories = _delta_categories(worktree, basis)
    friction: list[str] = []
    findings = _open_findings(worktree / ledger_rel, basis.prior_round, friction)
    touched = delta_category_roles(
        scope_tier,
        categories,
        mutates_persisted_state=mutates_persisted_state,
        has_ticket_context=has_ticket_context,
        large_diff=large_diff,
    )
    known = _open_reviewers(findings, friction)
    emit_json(
        {
            "prior_head": basis.prior_head,
            "head": basis.head,
            "prior_round": basis.prior_round,
            "roster": list(dict.fromkeys([FLOOR_ROLE, *touched, *known])),
            "floor": FLOOR_ROLE,
            "categories": [name for name, on in categories._asdict().items() if on],
            "open_findings": [_finding_body(af) for af in findings],
            "friction_lines": friction,
            "instructions": _INSTRUCTIONS.format(
                prior_head=basis.prior_head, head=basis.head, base=base
            ),
        }
    )
