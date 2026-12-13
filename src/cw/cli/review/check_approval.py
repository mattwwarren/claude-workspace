"""``cw review check-approval`` — finalize Step 4.0's verdict command (#2773).

Step 4.0 refuses to ship a large-tier ticket whose review approval is missing
or stale. The decision used to be an ~80-line bash fence; it is now this
command, a thin adapter that turns the worker's ``cw-context.json`` and ``HEAD``
into the inputs of the one shared predicate
(:func:`cw.review_approval.evaluate_review_approval`), which the dispatch claim
gate and the repair recipes also call. The fence keeps only the exit-status
classification of a missing or outdated ``cw``.

The adapter reproduces the old fence's behaviour: the guard root is the git
toplevel of ``--worktree`` (or that directory when it is not in a repository),
overridden by the context's own ``worktree_path``; a context older than schema
14 is ``channel_absent``; the base branch is the context's merge base, read by
``base_branch_from_context`` (``base_branch``, else
``world_state_snapshot.origin_main_branch``), and must be a valid ref name.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import click

from cw._git import LOCAL_GIT_TIMEOUT_SECONDS, run_git
from cw.auto_dev_result import SCOPE_TIER_LARGE
from cw.cli._base import handle_errors
from cw.cli.review._group import review
from cw.cli.review.attestation_context import (
    attestation_schema_ok,
    live_client,
    raw_attestation,
)
from cw.cli.review.converge import read_context
from cw.context_queue_metadata import base_branch_from_context
from cw.large_tier_release import (
    RULE_LINE_PREFIX,
    ReleaseCheck,
    ResolvedRelease,
    check_attestation_release,
    configured_engine_skill,
    evaluate_large_tier_release,
    resolve_large_tier_release,
    rule_name,
    tolerance_resolver,
)
from cw.models.client import CLIENT_CONTEXT_KEY
from cw.models.large_tier_release import (
    DEFAULT_LARGE_TIER_RELEASE,
    LARGE_TIER_RELEASE_APPROVAL,
    SOURCE_DEFAULT,
)
from cw.review_approval import (
    APPROVAL_CHANNEL_ABSENT,
    APPROVAL_UNREADABLE,
    ApprovalInputs,
    ApprovalVerdict,
    evaluate_review_approval,
    render_verdict_line,
    resolve_commit,
)
from cw.review_attestation_tolerance import renumber_patterns_for

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.models import ClientConfig

# The first cw-context schema that carries ``queue_metadata.review_approval``.
_MIN_APPROVAL_SCHEMA = 14
_CONTEXT_RELATIVE_PATH = Path(".claude") / "cw-context.json"

_TIER_HELP = (
    "The resolved scope.tier, verbatim. Only exactly 'small' or 'large' is "
    "accepted; any other value prints an unresolved_tier park."
)
_WORKTREE_HELP = (
    "Directory to run git in; its repository root is the guard root, or the "
    "directory itself when it is not in a repository. Default: the current "
    "directory."
)
_CONTEXT_HELP = (
    "Path to cw-context.json. Default: <guard root>/.claude/cw-context.json."
)


def _guard_root(worktree: Path) -> Path:
    """The git toplevel of *worktree*, or *worktree* itself when it has none."""
    try:
        result = run_git(
            ["rev-parse", "--show-toplevel"],
            cwd=worktree,
            capture_output=True,
            timeout=LOCAL_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return worktree
    top = result.stdout.strip()
    return Path(top) if result.returncode == 0 and top else worktree


def _string_field(container: object, *keys: str) -> str | None:
    """The string at ``container[k0][k1]...``, None for any other shape."""
    value: object = container
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value if isinstance(value, str) else None


def _valid_branch(root: Path, name: str | None) -> str | None:
    """*name* when it is a valid branch ref name, else None."""
    if not name:
        return None
    try:
        result = run_git(
            ["check-ref-format", f"refs/heads/{name}"],
            cwd=root,
            capture_output=True,
            timeout=LOCAL_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return name if result.returncode == 0 else None


def _schema_ok(context: dict[str, object]) -> bool:
    schema = context.get("schema_version")
    return (
        isinstance(schema, int)
        and not isinstance(schema, bool)
        and schema >= _MIN_APPROVAL_SCHEMA
    )


class _Judged(NamedTuple):
    """A Step 4.0 verdict and the release mode it was judged under."""

    verdict: ApprovalVerdict
    release: ResolvedRelease


_DEFAULT_RELEASE = ResolvedRelease(DEFAULT_LARGE_TIER_RELEASE, SOURCE_DEFAULT)


def _attestation_probe(
    context: dict[str, object],
    root: Path,
    live: ClientConfig | None,
    *,
    head_sha: str | None,
) -> Callable[[], ReleaseCheck]:
    """The lazy ``large_tier_release: attestation`` check for this context.

    The attestation is the context's claim, verified through the shared
    verdict (ticket, client, head, tolerated commits); the engine and the
    merge tolerance come from the live client config, never from the context.
    A context below the attestation schema cannot carry one, so it never
    releases.
    """

    def probe() -> ReleaseCheck:
        if not attestation_schema_ok(context):
            return ReleaseCheck(False, "cw-context predates the attestation channel")
        return check_attestation_release(
            raw_attestation(context),
            expected_ticket=_string_field(context, "ticket_id"),
            expected_client=_string_field(context, CLIENT_CONTEXT_KEY),
            configured_engine=configured_engine_skill(live),
            repo=root,
            head_sha=head_sha,
            merge_tolerance_for=tolerance_resolver(
                live, root, base_branch_from_context(context)
            ),
            renumber_patterns=renumber_patterns_for(live),
        )

    return probe


def _large_verdict(worktree: Path, context_path: Path | None) -> _Judged:
    """The verdict for a ``large`` tier, from the context at the guard root."""
    root = _guard_root(worktree)
    ctx_path = context_path or root / _CONTEXT_RELATIVE_PATH
    context = read_context(ctx_path)
    override = _string_field(context, "worktree_path")
    if override:
        root = Path(override)
        if context_path is None:
            ctx_path = root / _CONTEXT_RELATIVE_PATH
            context = read_context(ctx_path)
    if context is None:
        return _Judged(
            ApprovalVerdict(
                APPROVAL_UNREADABLE,
                f"{ctx_path} is missing, unreadable or not valid JSON",
            ),
            _DEFAULT_RELEASE,
        )
    if not _schema_ok(context):
        return _Judged(
            ApprovalVerdict(
                APPROVAL_CHANNEL_ABSENT,
                "cw-context schema_version is below 14 or malformed",
            ),
            _DEFAULT_RELEASE,
        )
    approval = ("queue_metadata", "review_approval")
    inputs = ApprovalInputs(
        tier=SCOPE_TIER_LARGE,
        approver_kind=_string_field(context, *approval, "approver_kind"),
        approved_sha=_string_field(context, *approval, "reviewed_sha"),
        base_branch=_valid_branch(root, base_branch_from_context(context)),
    )
    head_sha = resolve_commit(root, "HEAD").sha
    live = live_client(_string_field(context, CLIENT_CONTEXT_KEY))
    release = resolve_large_tier_release(live, _string_field(context, "lane"))
    verdict = evaluate_large_tier_release(
        inputs,
        release=release.mode,
        attestation=_attestation_probe(context, root, live, head_sha=head_sha),
        repo=root,
        head_sha=head_sha,
    )
    return _Judged(verdict, release)


@review.command(name="check-approval")
@click.option("--tier", required=True, help=_TIER_HELP)
@click.option(
    "--worktree",
    type=click.Path(path_type=Path),
    default=".",
    show_default=False,
    help=_WORKTREE_HELP,
)
@click.option(
    "--context", "context_path", type=click.Path(path_type=Path), help=_CONTEXT_HELP
)
@handle_errors
def check_approval(tier: str, worktree: Path, context_path: Path | None) -> None:
    """Print the Step 4.0 large-tier review approval verdict (#2773).

    Evaluates the review approval recorded in the worker's cw-context against
    HEAD with the same predicate the dispatch claim gate applies, and prints
    exactly one line: REVIEW_APPROVAL_NOT_REQUIRED, REVIEW_APPROVAL_RECORDED,
    or REVIEW_APPROVAL_PARK: <token> — <detail> (token: missing, stale,
    channel_absent, unreadable or unresolved_tier). Exits 0 for every verdict,
    parks included; a nonzero exit means cw itself failed, which finalize Step
    4.0 treats as a park. Never writes.
    """
    if tier == SCOPE_TIER_LARGE:
        judged = _large_verdict(worktree.resolve(), context_path)
    else:
        # Not large: no context is read, so only the tier decides the verdict.
        small = evaluate_review_approval(
            ApprovalInputs(tier, None, None, None), repo=worktree, head_sha=None
        )
        judged = _Judged(small, _DEFAULT_RELEASE)
    click.echo(render_verdict_line(judged.verdict))
    # Stdout stays the one verdict line. The rule that released or parked is
    # named on stderr only when the lane opted out of the default, so a default
    # lane's output is byte for byte what it was before #4209.
    if judged.release.mode != LARGE_TIER_RELEASE_APPROVAL:
        rule = rule_name(judged.verdict)
        click.echo(
            f"{RULE_LINE_PREFIX}{rule} (large_tier_release={judged.release.mode}, "
            f"set by {judged.release.source})",
            err=True,
        )
