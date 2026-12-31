"""``cw review converge delta-confirm`` -- the cw-recorded resolution or autofix
round (#2980, #3729).

A clean-mode ledger converges at ``last_clean_sha``. When HEAD then moves by a
merge of ``origin/<default>`` that git itself would write, the move is
tolerated (ADR-0022). When the merge carries a conflict resolution or a hand
edit, the tolerance rejects the move as ``not_textually_clean`` and
``verify-tip`` parks the tip. This command records the move with a much
smaller round instead of a full one: one review pass on the ledger's
independent confirm backend over only the resolution, the diff from the tree
``git merge-tree`` writes (conflict markers left in) to the merge commit's own
tree, with the branch's own hunks in those files as context. cw runs the
reviewer and writes the ledger itself, as the codex lane's Claude confirm does
(``codex_clean_confirm._record_confirm_round``): a worker can never
self-report a ``delta`` round through ``record-round``.

Eligibility is :func:`~cw.review_convergence.assess_resolution_round`, with
the tolerance read from the LIVE client config (``tolerance_for_client``),
never from the worker-writable cw-context: a context that claims the
tolerance while the client does not is refused (``tolerance_off``). Any
refusal is a one-line ``CwError`` (exit 1) before the reviewer runs, and
nothing is written.

When the resolution assessment refuses, the move may instead be plain commits
that are exactly the repo's own autofix output on the clean sha (#3729).
:func:`cw.autofix_only.assess_autofix_round` proves that in scratch
worktrees, reading the commands, script and tool config from the client's
``default_branch`` (ADR-0024 invariant 1), before any ledger lock
(ADR-0019). It plans the same kind of round over the clean-to-HEAD tree diff,
with no branch context. A proof-stage refusal is appended to the resolution
refusal as ``; autofix: <reason>``; a shape refusal (the move is not plain
commits) is not.

The failure contract is ``cw review confirm``'s, through the shared
:func:`~cw.cli.review.confirm.verified_verdict`: exit 3 the backend is down,
exit 4 the round failed on content (including a worktree mutated during the
call), exit 1 a ``CwError`` (including HEAD moving during the review or a
verdict for another sha); nothing is recorded on any of them. On success the
verdict goes through ``suppress_settled`` and ``decide_verdict`` (SHOULD_FIX is
deferred, non-gating: this round has no adjudication boundary, so no finding
carries an explicit ``outcome: fix``), then ``from_verdict`` and
``record_delta_round``; the round's verdict file is written first and the
ledger last, as the commit point.

The command fetches nothing (a stale ``origin/<default>`` ref only refuses
more), emits no event of its own (the inner review emits its audit events), and
imposes no deadline on the review (ADR-0014).
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import click

from cw.autofix_only import SHAPE_REFUSALS, assess_autofix_round
from cw.cli._base import handle_errors
from cw.cli.review.commands import _utc_now_iso
from cw.cli.review.confirm import (
    posted_fields,
    require_backend_binary,
    resolve_round_inputs,
    run_backend_round,
    verified_verdict,
)
from cw.cli.review.converge import (
    converge,
    emit_json,
    ledger_option,
    require_ledger,
)
from cw.config import get_client
from cw.confirmation_jobs import ledger_digest, validate_managed_round
from cw.exceptions import CwError
from cw.read_only_guard import TurnSnapshot, take_snapshot
from cw.review_convergence import (
    AUTOFIX_FILES_KEY,
    AUTOFIX_KIND,
    REJECT_GIT_UNREADABLE,
    RESOLUTION_FILES_KEY,
    RESOLUTION_KIND,
    assess_resolution_round,
    decide_verdict,
    from_verdict,
    ledger_transaction,
    record_delta_round,
    rev_parse_or_none,
    save_ledger,
    save_round_verdict,
    shard_tally_from_verdict,
    suppress_settled,
    tolerance_for_client,
)
from cw.tolerated_paths import tolerated_paths

if TYPE_CHECKING:
    from cw.cli.review.confirm import RoundOutcome
    from cw.confirmation_jobs import ConfirmationRun
    from cw.models import ClientConfig, TicketTask
    from cw.review_convergence import (
        ConvergenceLedger,
        ResolutionPlan,
        RoundReport,
    )
    from cw.review_findings import ReviewVerdict

_REFUSED = "delta-confirm refused"


def delta_defer_rationale(backend: str, kind: str = RESOLUTION_KIND) -> str:
    """The rationale a delta round's deferred SHOULD_FIX findings carry."""
    if kind == AUTOFIX_KIND:
        return f"SHOULD_FIX from the {backend} autofix-only round; non-gating (#3729)"
    return (
        f"SHOULD_FIX from the {backend} conflict-resolution round; non-gating (#2980)"
    )


class DeltaRefusedError(CwError):
    """A ``delta-confirm`` refusal: one line, exit 1, nothing written."""

    __slots__ = ()

    def __init__(self, reason: str) -> None:
        super().__init__(f"{_REFUSED}: {reason}")


def _resolve_plan(
    *,
    client: str,
    ticket_id: str,
    worktree: Path,
    ledger_path: Path,
    task: TicketTask,
) -> tuple[ConvergenceLedger, str, ResolutionPlan]:
    """The ledger, HEAD and the round's plan, or a one-line refusal ``CwError``.

    The resolution assessment goes first; when it refuses, the autofix-only
    proof is tried (#3729).
    """
    client_config = get_client(client)
    tolerance = tolerance_for_client(client_config, task)
    head = rev_parse_or_none(worktree, "HEAD")
    if head is None:
        raise DeltaRefusedError(REJECT_GIT_UNREADABLE)
    ledger = require_ledger(ledger_path)
    if ledger.ticket_id != ticket_id:
        msg = (
            f"convergence ledger at {ledger_path} belongs to ticket "
            f"{ledger.ticket_id!r}, not {ticket_id!r}"
        )
        raise CwError(msg)
    assessment = assess_resolution_round(
        ledger, worktree, head_sha=head, tolerance=tolerance
    )
    if assessment.plan is not None:
        return ledger, head, assessment.plan
    plan = _autofix_fallback(
        client_config,
        ledger,
        worktree,
        head=head,
        refusal=assessment.refusal or "ineligible",
    )
    return ledger, head, plan


def _autofix_fallback(
    client_config: ClientConfig,
    ledger: ConvergenceLedger,
    worktree: Path,
    *,
    head: str,
    refusal: str,
) -> ResolutionPlan:
    """The autofix-only plan, or the resolution *refusal* (``DeltaRefusedError``).

    A proof-stage autofix refusal is appended as ``; autofix: <reason>``; a
    shape refusal is not, so a move that is not plain commits keeps the
    resolution refusal text unchanged.
    """
    # stays on client.default_branch: the autofix-only proof's commands, script
    # and tool config are review judgment (ADR-0024 invariant 1)
    default_branch = client_config.default_branch
    assessment = assess_autofix_round(
        ledger,
        worktree,
        head_sha=head,
        default_branch=default_branch,
        ticket_id=ledger.ticket_id,
        client=client_config.name,
    )
    if assessment.plan is not None:
        return assessment.plan
    reason = assessment.refusal
    if reason is not None and reason not in SHAPE_REFUSALS:
        refusal = f"{refusal}; autofix: {reason}"
    raise DeltaRefusedError(refusal)


def _validated(
    *,
    worktree: Path,
    head: str,
    backend: str,
    before: TurnSnapshot,
    outcome: RoundOutcome,
    tolerated: frozenset[str],
    recovery_refs: list[str],
) -> ReviewVerdict:
    """The verdict to record, after the G4 and sha checks (exit 1/3/4 otherwise).

    HEAD moving during the review is a ``CwError`` checked first, so it is
    never reported as a content failure; any other worktree change is exit 4.
    *tolerated* (#3693) must match the one the *before* snapshot used. A ref a
    read-only guard pinned (#4249) is named in the moved-HEAD message.
    """
    if rev_parse_or_none(worktree, "HEAD") != head:
        moved = f"HEAD moved during the review (was {head}); nothing recorded"
        if recovery_refs:
            moved += f"; reviewer write pinned at {', '.join(recovery_refs)}"
        raise DeltaRefusedError(moved)
    verdict, _reason = verified_verdict(
        backend=backend,
        worktree=worktree,
        before=before,
        outcome=outcome,
        tolerated=tolerated,
        recovery_refs=recovery_refs,
    )
    if verdict.reviewed_sha != head:
        other = (
            f"the verdict reviewed {verdict.reviewed_sha}, not HEAD {head}; "
            "nothing recorded"
        )
        raise DeltaRefusedError(other)
    return verdict


def _record(
    ledger_path: Path,
    ledger: ConvergenceLedger,
    verdict: ReviewVerdict,
    *,
    backend: str,
    head: str,
    managed: ConfirmationRun | None,
    kind: str = RESOLUTION_KIND,
) -> RoundReport:
    """Record the ``delta`` round; the verdict file first, the ledger last.

    *ledger* is the snapshot ``_resolve_plan`` loaded before an unbounded review
    (ADR-0014), and ``save_ledger`` overwrites the whole file. So the ledger on
    disk is re-read and compared with the snapshot first: a write by another
    converge command during the review (``settle``, ``finalize``, ``init``)
    would otherwise be silently lost, and ``report.round`` would be keyed to a
    stale round number, letting the verdict file overwrite another round's.
    Any difference refuses with nothing recorded. *kind* is the plan's
    (resolution or autofix), and picks the deferral rationale.
    """
    settled, _ = suppress_settled(ledger, verdict)
    decided = decide_verdict(settled, delta_defer_rationale(backend, kind))
    findings, unread = from_verdict(decided)
    shard_count, shards_reviewed = shard_tally_from_verdict(decided)
    updated, report = record_delta_round(
        ledger,
        backend=backend,
        reviewed_sha=head,
        findings=findings,
        roster=[record.reviewer_role for record in decided.agents_run],
        now=_utc_now_iso(),
        unread=unread,
        shard_count=shard_count,
        shards_reviewed=shards_reviewed,
    )
    with ledger_transaction(ledger_path) as locked:
        if require_ledger(locked) != ledger:
            changed = "ledger changed during the review; nothing recorded"
            raise DeltaRefusedError(changed)
        save_round_verdict(locked, report.round, decided)
        save_ledger(locked, updated)
    if managed is not None:
        managed.recorded_ledger = ledger_digest(updated)
    return report


@converge.command(name="delta-confirm")
@click.option(
    "--ticket-id", required=True, help="Ticket whose dev-queue row to review."
)
@click.option("--client", "-c", required=True, help="Client the ticket belongs to.")
@click.option(
    "--worktree",
    default=".",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    help="Worktree holding the branch under review.",
)
@ledger_option
@click.option(
    "--model",
    default=None,
    help="Reviewer model. Default: the backend's own configured model.",
)
@click.option(
    "--reasoning-effort",
    default=None,
    help=(
        "Codex reasoning effort. Default: the codex default (high). "
        "Codex only; ignored when the ledger's confirm backend is claude."
    ),
)
@handle_errors
def converge_delta_confirm(
    ticket_id: str,
    client: str,
    worktree: Path,
    ledger_rel: Path,
    model: str | None,
    reasoning_effort: str | None,
) -> None:
    """Review only the conflict resolution of a default-branch merge, or an
    autofix-only commit (#2980, #3729).

    Use it when `verify-tip` prints `delta_confirm_eligible: true`. Runs one
    review pass, with no fix loop, on the ledger's independent confirm backend
    (codex or claude, whichever the ledger recorded) over just the resolution:
    the diff runs from the files as `git merge-tree` wrote them, conflicts left
    in, to the files as the merge commit committed them. The branch's own hunks
    in those files are given as context only, and merges git wrote itself are
    not reviewed. The task's lane decides how the pass runs. With
    codex_review_per_role omitted or false it is one session (codex: one turn
    per shard; claude: one claude -p call) that reads the ticket itself, runs
    one reviewer subagent per role and posts its own findings comment. With
    codex_review_per_role: true on the lane, or a client with review.engine set,
    it is one call per reviewer role, which posts nothing. A clean round records
    a `delta` round and moves `last_clean_sha` to HEAD. Findings record a
    `delta` round too and reopen the loop (`decision: "continue"`; a SHOULD_FIX
    is deferred and non-gating). Re-run `verify-tip` afterwards: it, not this
    command, decides whether the tip is accepted. Fetches nothing and sets no
    deadline on the review.

    An autofix-only move (plain commits after the clean round whose tree equals
    what the repo's own ruff autofix commands produce from the clean sha) is
    reviewed the same way over just that diff, as a `delta` round. The commands,
    the `detect-gates` script and the tool config are read from the client's
    default branch in git, never from the branch, and ruff is installed from the
    default branch's `uv.lock`; the proof runs in a scratch worktree at the clean
    sha.

    The command itself posts nothing and changes no dev-queue status or stage.
    A one-session round's session posts its own findings comment, and the
    command stores the reported comment ids on the ticket's dev-queue rows,
    also when it then exits non-zero; a failure to store them is logged and
    leaves the exit code unchanged. A per-role or engine round posts nothing and
    writes nothing to the row.

    Exit codes:

    0: a round was recorded. Prints the round report JSON plus
    `resolution_files` (or `autofix_files` for an autofix-only move), and for a
    one-session round also `posted_comment_ids` (the comment ids the session
    reported) and `post_failure_reason` (null, or why a post failed or its ids
    could not be stored on the dev-queue row). Read `decision`; 0 does not mean
    clean.

    1: refused, or a cw error. Prints one line on stderr and writes nothing to
    the ledger:
    `delta-confirm refused: <reason>`, where <reason> is one of tolerance_off
    (the client is not in clean mode with default_merge_tolerance on; the live
    client config is read, never the cw-context), ledger_not_confirmable (the
    ledger is not converged, has no independent confirm, or HEAD is the clean
    sha), no_default_ref, clean_not_ancestor, no_merge, non_merge_commit <sha7>,
    not_two_parent <sha7>, second_parent_not_on_default <sha7>,
    merge_tree_unavailable <sha7>, no_resolution (every merge since the clean
    sha is one git would write itself), multiple_resolutions, markers_left (an
    added line of the resolution is a conflict marker), empty_resolution
    (the resolution was committed with its conflict markers unchanged) or
    git_unreadable. When the move is plain commits and the autofix proof ran
    and refused, `; autofix: <reason>` is appended to that line, where <reason>
    is one of trust_unavailable, no_autofix_commands,
    unsupported_autofix_command, tool_env_unavailable, autofix_unavailable,
    empty_autofix or autofix_mismatch (any other autofix reason is not
    appended). Also exit 1: the ledger belongs to another ticket, HEAD
    moved during the review, the ledger changed during the review, or the
    verdict reviewed a sha other than HEAD.

    3: the confirm backend is down (binary_missing, backend_error, crash);
    prints {"available": false, "backend": ..., "cause": ..., "detail": ...}.
    Nothing is recorded.

    4: the round failed on a healthy backend (plan_missing_context, partial,
    reviewers_failed, worktree_mutated, discarded_findings, input_too_large,
    file_too_large); prints {"available": true, "backend": ..., "round_failed":
    true, "cause": ..., "detail": ...}, plus actual_chars, max_chars and file
    when known. plan_missing_context means a one-session round could not read
    the ticket; it is not retry-eligible, and its detail names the failed tool,
    the lane key and what the harness must allow. Nothing is recorded on the
    ledger; the full review round is the fallback.

    2: a usage error.
    """
    task, base_branch = resolve_round_inputs(
        ticket_id=ticket_id, client=client, worktree=worktree, default_branch=None
    )
    ledger_path = worktree / ledger_rel
    ledger, head, plan = _resolve_plan(
        client=client,
        ticket_id=ticket_id,
        worktree=worktree,
        ledger_path=ledger_path,
        task=task,
    )
    backend = ledger.confirm_backend
    require_backend_binary(backend)
    tolerated = tolerated_paths(get_client(client))
    before = take_snapshot(worktree, tolerated=tolerated)
    managed = validate_managed_round(worktree, head=head, backend=backend)
    recovery_refs: list[str] = []
    outcome = run_backend_round(
        backend=backend,
        task=task,
        worktree=worktree,
        base_branch=base_branch,
        base_ref=base_branch,
        model=model,
        reasoning_effort=reasoning_effort,
        resolution=plan.spec,
        tolerated=tolerated,
        recovery_refs=recovery_refs,
    )
    verdict = _validated(
        worktree=worktree,
        head=head,
        backend=backend,
        before=before,
        outcome=outcome,
        tolerated=tolerated,
        recovery_refs=recovery_refs,
    )
    if managed is not None:
        managed.pin.check(worktree)
    report = _record(
        ledger_path,
        ledger,
        verdict,
        backend=backend,
        head=head,
        managed=managed,
        kind=plan.spec.kind,
    )
    body = report.model_dump(mode="json")
    files_key = (
        AUTOFIX_FILES_KEY if plan.spec.kind == AUTOFIX_KIND else RESOLUTION_FILES_KEY
    )
    body[files_key] = list(plan.spec.paths)
    body.update(posted_fields(outcome))
    emit_json(body)
