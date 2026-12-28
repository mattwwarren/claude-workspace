"""Dev-queue ``approve`` command: plan/review/operator-signoff gate clearing,
the printed plan-approved comment, the ``--scope-drift`` grant (#2337), and
the ``--override-must-fix`` codex MUST_FIX override (#2205), which also
releases a ``review_confirm_must_fix`` park (#3042).

Split out of ``crud`` (#2337) so the approve surface -- which carries its own
printed-comment text -- lives apart from the plain queue mutations.
"""

from __future__ import annotations

import json
import re
from functools import partial
from typing import TYPE_CHECKING

import click
import yaml

from cw._git import FULL_COMMIT_ID_RE
from cw.cli._base import handle_errors
from cw.cli._caller_comment import echo_comment_for_caller, removed_option
from cw.cli._worker_guard import refuse_inside_dispatch_worker
from cw.cli.routed_orphan_close import close_routed_result_sessions_for_ticket
from cw.config import get_client, load_orchestrator_config
from cw.dev_queue import (
    BODY_DRIFT_WARNING_KEY,
    approve_must_fix_override_ticket,
    approve_scope_drift_ticket,
    approve_ticket,
    resolve_client,
    revoke_plan_approval,
)
from cw.dev_queue.approval import (
    AUDIT_EVENT_RECORDED_KEY,
    RETURNED_PLAN_UNSIGNED_KEY,
    REVIEW_APPROVED_SHA_KEY,
    REVIEW_APPROVER_KIND_KEY,
    REVIEW_LESS_RELEASE_KEY,
)
from cw.dev_queue.next_commands import human_gate_settled_notice, is_human_kept_gate
from cw.dev_queue.plan_ledger_gate import PLAN_LEDGER_PENDING_KEY
from cw.dev_queue.plan_signing import resolve_plan_signer
from cw.dev_queue.scope_drift_guard import (
    PARK_CHANGED,
    ScopeGrantExpectation,
    ScopeGrantNotAppliedError,
)
from cw.events import record_event
from cw.exceptions import ApproveGateError, ConfigValidationError, CwError
from cw.models import (
    PLAN_APPROVED_FINGERPRINT_KEY,
    PLAN_PROMOTED_KEY,
    OrchestratorEventType,
)
from cw.plan_fingerprint import is_plan_draft_fingerprint
from cw.pr_hydrate import _resolve_repo_slug
from cw.ticket_view import ViewSources, lock_scope_grant_park
from cw.worktree import _git_dir

from ._group import dev_queue
from ._loop_warning import warn_if_dispatch_loop_stale
from ._plan_marker import _plan_approved_marker
from ._settle import SettleOutcome, settle_lagging_row
from .show import echo_resulting_row

if TYPE_CHECKING:
    from cw.models import OrchestratorConfig


@dev_queue.command(name="revoke-plan-approval")
@click.argument("ticket_id")
@click.option("--client", "client", "-c", default=None, help="Client name.")
@handle_errors
def revoke_plan_approval_command(ticket_id: str, client: str | None) -> None:
    """Durably revoke a PLAN approval before applying new resolutions."""
    config = load_orchestrator_config()
    resolved = resolve_client(ticket_id, config, client)
    # bounded=True (#2501): nothing precedes the lock. The headless plan-stage
    # worker also runs this command; a timeout makes it exit blocked (fail
    # closed) instead of hanging behind a wedged queue lock.
    result = revoke_plan_approval(ticket_id, resolved, bounded=True)
    if result["cleared"]:
        click.echo(
            f"Revoked plan approval for {ticket_id} ({resolved}); "
            "plan_approved_at and plan_approved_fingerprint cleared."
        )
    else:
        click.echo(f"No durable plan approval to revoke for {ticket_id} ({resolved}).")


# The plan-approved marker strings themselves live in `_plan_marker` (#2194),
# alongside their shape validator -- and are distinct from lifecycle.py's
# `_PLAN_SPEC_MARKER`/`_PLAN_SOUNDNESS_MARKER` pair (the coded
# plan-quality-review gate). See GitHub #1419.

# Refusal shown when `approve` runs inside a headless dispatch worker (#2776).
_APPROVE_IN_WORKER_MSG = (
    "Refusing to approve a gate from inside a dispatch worker "
    "(.claude/cw-context.json reports headless). An approval is the evidence "
    "a downstream plan or ship gate trusts, so a worker must not mint its "
    "own. Run `cw dev-queue approve` from the orchestrator session."
)

# How much of the bound head SHA the --scope-drift success message shows.
_HEAD_SHA_DISPLAY_LEN = 12


def _plan_requeue_note(
    ticket_id: str, resolved: str, result: dict[str, str | bool | None]
) -> str | None:
    """The echo for a PLAN requeue that is not the plain unreviewed-plan one.

    Two causes, each with its own recovery: a returned plan nothing could sign
    (#4042), and a plan findings ledger that holds the row (#4254). None for
    every other result.
    """
    if result.get(RETURNED_PLAN_UNSIGNED_KEY):
        return (
            f"Re-queued {ticket_id} ({resolved}) at the plan stage: no reviewed"
            " returned plan to sign, so nothing was signed or approved. Run"
            " `approve` again once planning parks a reviewed plan."
        )
    if result.get(PLAN_LEDGER_PENDING_KEY):
        return (
            f"Re-queued {ticket_id} ({resolved}) at the plan stage: the plan"
            " findings ledger holds an open blocking finding or decision, or"
            " could not be read, so the plan does not advance. The approval is"
            " recorded on the dev-queue row; it does not clear the ledger."
            " Dispatch to review the plan again; if that run parks on an open"
            " decision, answer it with"
            f" `cw dev-queue resolve {ticket_id} -c {resolved}"
            " --file <decisions.md>`."
        )
    return None


def _bound_fingerprint(result: dict[str, str | bool | None]) -> str | None:
    """The approval's plan-draft fingerprint, or None when there is none.

    ``_stamp_plan_approval`` records only a well-formed digest or None
    (#2382: a malformed agent-produced value is stamped as None with a
    warning that reports its length, never the value), so the shape check
    here is a boundary guard on the value that lands in a tracker comment,
    where a ``-->`` fragment would break out of the HTML comment. A
    non-string (no approval bound a draft) is None.
    """
    raw = result[PLAN_APPROVED_FINGERPRINT_KEY]
    return raw if isinstance(raw, str) and is_plan_draft_fingerprint(raw) else None


def _emit_plan_approved_comment(result: dict[str, str | bool | None]) -> None:
    """Print the plan-approved comment for the caller to post (#4605).

    Printed for a PLAN-stage approval only, and not when nothing was signed or
    approved (an unsigned returned plan). The marker is bound to the approval's
    draft fingerprint when that is well formed (#2194). It is audit-only:
    nothing reads it back as approval evidence, which lives on the row.
    """
    if result["from_stage"] != "plan" or result.get(RETURNED_PLAN_UNSIGNED_KEY):
        return
    echo_comment_for_caller(
        _plan_approved_marker(_bound_fingerprint(result)),
        heading=(
            "Plan-approved comment (audit-only; post it with your tracker's own tool):"
        ),
    )


def _close_orphans_after_approve(
    ticket_id: str, resolved: str, config: OrchestratorConfig, *, command: str
) -> None:
    """Close the ticket's orphaned routed-result sessions after the approval.

    Runs after the transition succeeded (#2517), so nothing irreversible
    precedes it; a close that cannot be confirmed raises a ``CwError`` that
    says the ticket is already approved.
    """
    close_routed_result_sessions_for_ticket(
        ticket_id, resolved, command=command, config=config, after_transition=True
    )


def client_repo_slug(client_name: str) -> str | None:
    """The origin ``owner/repo`` a scope-drift grant binds to, resolved here.

    Resolved in the CLI, before the queue lock: ``cw.dev_queue`` cannot import
    ``cw.pr_hydrate`` (import cycle), and the slug is a git read (#3772). ``None``
    when the client or origin cannot be read. The guarded path requires a
    repository binding and refuses when the slug is absent.
    """
    try:
        return _resolve_repo_slug(_git_dir(get_client(client_name)))
    except (CwError, OSError, ValueError, yaml.YAMLError):
        return None


def _load_scope_drift_config(guarded: bool) -> OrchestratorConfig:
    if not guarded:
        return load_orchestrator_config()
    try:
        return load_orchestrator_config(create=False, strict_root=True)
    except (ConfigValidationError, OSError, ValueError, yaml.YAMLError) as exc:
        raise ScopeGrantNotAppliedError(PARK_CHANGED) from exc


def _approve_scope_drift(
    ticket_id: str,
    client: str | None,
    scope_drift: str,
    expected: ScopeGrantExpectation | None,
) -> None:
    """The ``--scope-drift`` branch of ``dev_queue_approve`` (#2337)."""
    extra_files = [path.strip() for path in scope_drift.split(",") if path.strip()]
    # bounded=True (#2501): operator command. settle_lagging_row (#2692) may
    # first route this row's recorded sentinel under its OWN bounded lock (the
    # routing the dispatch loop would apply); a timeout here leaves the row
    # parked where the loop would have put it, a clean retry. The routed-orphan
    # close (#2517) runs after the transition.
    try:
        config = _load_scope_drift_config(guarded=expected is not None)
        try:
            resolved = resolve_client(ticket_id, config, client)
        except CwError as exc:
            if expected is not None:
                raise ScopeGrantNotAppliedError(PARK_CHANGED) from exc
            raise
        # Settling a guarded request could write before its comparison fails.
        if expected is None:
            settle_lagging_row(ticket_id, resolved)
        result = approve_scope_drift_ticket(
            ticket_id,
            resolved,
            extra_files,
            bounded=True,
            repo=client_repo_slug(resolved),
            expected=expected,
        )
    except ScopeGrantNotAppliedError as exc:
        click.echo(json.dumps({"scope_grant": "not_applied", "reason": exc.reason}))
        raise
    click.echo(
        f"Approved scope drift for {ticket_id} ({resolved}):"
        f" {result['from_stage']} -> {result['to_stage']}. Allowed extra files:"
        f" {', '.join(result['extra_files'])}. Bound to branch head"
        f" {result['approved_head'][:_HEAD_SHA_DISPLAY_LEN]}; the next dispatch"
        " re-runs the scope-conformance gate with them allowed."
    )
    dropped = result["dropped_review_feedback_sha"]
    if dropped is not None:
        click.echo(
            f"Dropped stale review feedback pinned to {dropped[:_HEAD_SHA_DISPLAY_LEN]}"
            " (the branch head moved past it). The re-run implements the plan"
            " without it; for a fresh report, requeue with"
            f" `cw dev-queue requeue {ticket_id} -c {resolved} --stage impl"
            " --review-feedback-file <file>`."
        )
    if expected is None:
        echo_resulting_row(ticket_id, resolved)
    else:
        # Rendering the successful grant must not bootstrap an absent config.
        echo_resulting_row(ticket_id, resolved, sources=ViewSources(config=config))
    _close_orphans_after_approve(
        ticket_id, resolved, config, command="approve --scope-drift"
    )


def _echo_review_approval(
    ticket_id: str, resolved: str, result: dict[str, str | bool | None]
) -> None:
    """Say which reviewed head a REVIEW-stage approval was bound to (#2767).

    Prints only when this call recorded a review approval. The two keys are
    read with ``.get`` (A12): a result without them recorded none.
    """
    kind = result.get(REVIEW_APPROVER_KIND_KEY)
    if kind is None:
        return
    sha = result.get(REVIEW_APPROVED_SHA_KEY)
    if isinstance(sha, str):
        tail = (
            f"reviewed head {sha[:_HEAD_SHA_DISPLAY_LEN]}. Finalize ships the"
            " branch only if that commit is still in its history and nothing"
            " but merges of the default branch lands after it; any other later"
            " commit parks it at finalize, to be returned to review for"
            " re-approval."
        )
    else:
        tail = (
            "reviewed head <not reported by the review sentinel>. Finalize"
            " cannot match a head to it and will park the ticket at finalize,"
            " to be returned to review for re-approval."
        )
    click.echo(
        f"Review approval recorded for {ticket_id} ({resolved}):"
        f" approver_kind={kind}, {tail}"
    )


def _echo_review_less_release(
    ticket_id: str, resolved: str, result: dict[str, str | bool | None]
) -> None:
    """Report a #2779 review-less release and show the row.

    The library recorded the release's own ``TICKET_APPROVED`` event, so no
    generic CLI event is added, and the row stays parked, so there is no
    routed-result orphan to close.
    """
    head = str(result[REVIEW_APPROVED_SHA_KEY])[:_HEAD_SHA_DISPLAY_LEN]
    click.echo(
        f"Review-less release recorded for {ticket_id} ({resolved}):"
        f" approver_kind=operator, branch head {head}. This lane has no review"
        " stage, so nothing reviewed that head and you are vouching for it;"
        " inspect it first (run `git log --oneline` in the ticket's worktree)."
        " The row is still parked; run `cw dev-queue requeue"
        f" {ticket_id} --client {resolved} --stage finalize` to ship it."
        " Finalize ships only while that commit is still in its history and"
        " nothing but merges of the default branch lands after it; any other"
        " later commit parks it again, to be re-approved with this command."
    )
    echo_resulting_row(ticket_id, resolved)


def _approve_must_fix_override(ticket_id: str, resolved: str, reason: str) -> None:
    """The ``--override-must-fix`` branch of ``dev_queue_approve`` (#2205)."""
    # bounded=True (#2501): operator command. settle_lagging_row (#2692) may
    # first route this row's recorded sentinel under its OWN bounded lock (the
    # routing the dispatch loop would apply); a timeout here leaves the row
    # parked where the loop would have put it, a clean retry.
    result = approve_must_fix_override_ticket(ticket_id, resolved, reason, bounded=True)
    count = len(result["finding_ids"])
    noun = "finding" if count == 1 else "findings"
    actor = result["actor"] or "<unresolved operator>"
    message = (
        f"Recorded MUST_FIX override for {ticket_id} ({resolved}) at"
        f" {result['stage']}: {count} {noun} on reviewed commit"
        f" {result['reviewed_sha'][:_HEAD_SHA_DISPLAY_LEN]}, by {actor}. The row"
        " is unchanged; run `cw dev-queue requeue"
        f" {ticket_id} --client {resolved} --stage finalize` to ship it."
        " The override also records a review approval bound to that commit, so"
        " a large ticket passes finalize's approval check while HEAD stays on"
        " it. If the ticket or lane has a finalize hold, operator signoff or"
        " scope_hint: large, this step is the human's."
    )
    overridden_round = result.get("ledger_overridden_round")
    if overridden_round is not None:
        # #2834: the override converged the clean-mode ledger itself.
        message += (
            " The override also converged the clean-mode convergence ledger"
            f" past Claude confirm round {overridden_round}: its findings are"
            " settled as operator-deferred, and `cw review converge"
            " history-comment` shows the audited override."
        )
    click.echo(message)
    echo_resulting_row(ticket_id, resolved)


def _raise_on_exclusive_flags(
    *, scope_drift: str | None, override_must_fix: bool
) -> None:
    """Refuse the mutually exclusive approve flags (PLR0912 extraction)."""
    if override_must_fix and scope_drift is not None:
        msg = "--override-must-fix is mutually exclusive with --scope-drift"
        raise click.UsageError(msg)


def _raise_if_settled_into_human_gate(outcome: SettleOutcome) -> None:
    """Stop a plain approve whose settle just routed the row to a human gate.

    #2692 R8: the caller never saw the parked row, so releasing it in the
    same invocation would let one blind ``approve`` ship past a gate the
    human opted into. An explicit second ``approve`` releases it.
    """
    if outcome.routed and outcome.row is not None and is_human_kept_gate(outcome.row):
        raise ApproveGateError(human_gate_settled_notice(outcome.row))


def _scope_grant_expectation(
    scope_drift: str | None,
    head: str | None,
    park: str | None,
    *,
    infer_client: bool,
) -> ScopeGrantExpectation | None:
    if head is None and park is None:
        return None
    if scope_drift is None:
        msg = "--expected-head and --expected-park require --scope-drift"
        raise click.UsageError(msg)
    if head is None or park is None:
        msg = "--expected-head and --expected-park must be supplied together"
        raise click.UsageError(msg)
    if not FULL_COMMIT_ID_RE.fullmatch(head) or not re.fullmatch(r"[0-9a-f]{64}", park):
        msg = (
            "--expected-head must be a full lowercase commit ID and"
            " --expected-park a 64-character lowercase hex token"
        )
        raise click.UsageError(msg)
    return ScopeGrantExpectation(
        head, park, partial(lock_scope_grant_park, infer_client=infer_client)
    )


@dev_queue.command(name="approve")
@click.argument("ticket_id")
@click.option("--client", "-c", default=None, help="Client name.")
@removed_option(
    "--post-marker",
    "--post-marker was removed: `cw dev-queue approve` posts and queues nothing."
    " It prints the plan-approved comment for a PLAN-stage approval; post that"
    " text with your tracker's own tool.",
)
@click.option(
    "--scope-drift",
    "scope_drift",
    default=None,
    help=(
        "Approve plan_scope_drift for a ticket parked at IMPL: a"
        " comma-separated list of exact repo-relative paths (no globs or"
        " directories) the operator allows beyond the plan's Files Modified."
        " Recorded on the row as a grant bound to the branch head, repository,"
        " review policy and plan of record. A later repair dispatch re-uses"
        " the grant while it still verifies, and only new paths are"
        " re-presented."
    ),
)
@click.option(
    "--expected-head",
    help="With --scope-drift and --expected-park: require this exact reviewed PR head.",
)
@click.option(
    "--expected-park",
    help=(
        "With --scope-drift and --expected-head: require scope_decision.park_token"
        " from dev-queue show --json."
    ),
)
@click.option(
    "--override-must-fix",
    "override_must_fix",
    is_flag=True,
    default=False,
    help=(
        "Ship past a codex MUST_FIX park (#2205) or a"
        " review_confirm_must_fix park (#3042, the confirm round after a"
        " repo review engine pass; its saved round verdict is the one"
        " overridden): records a durable"
        " operator override on the ticket, bound to the reviewed commit"
        " and the exact MUST_FIX findings on that verdict. The override"
        " is recorded, audited (actor, reason, reviewed SHA, finding"
        " identities), and does not itself advance the stage -- run"
        " `cw dev-queue requeue --stage finalize` afterward. A later"
        " review round or a moved HEAD invalidates it; FINALIZE"
        " re-checks both before shipping. Requires --reason. Mutually"
        " exclusive with --scope-drift."
    ),
)
@click.option(
    "--reason",
    "override_reason",
    default=None,
    help=(
        "Operator justification for --override-must-fix, recorded"
        " verbatim on the override record and rendered into the PR"
        " body's Operator override section. Required when"
        " --override-must-fix is passed; ignored otherwise."
    ),
)
@handle_errors
def dev_queue_approve(
    ticket_id: str,
    client: str | None,
    scope_drift: str | None,
    expected_head: str | None,
    expected_park: str | None,
    override_must_fix: bool,
    override_reason: str | None,
) -> None:
    """Approve a plan/review gate, or clear an operator-signoff gate.

    The ticket must be BLOCKED_ON_USER with last_result status of
    plan_pending_approval or review_pending_approval, or already parked
    AWAITING_OPERATOR_SIGNOFF (RFC 0007 Phase 3). Approving a REVIEW-stage
    gate on a ticket with signoff configured re-routes it to
    AWAITING_OPERATOR_SIGNOFF instead of advancing -- run `approve` again
    to clear it.

    A REVIEW-stage approval is recorded on the row, bound to the head the
    review ran against, and the command prints that head. Finalize ships a
    large ticket only while that commit is in its history with nothing but
    merges of the default branch after it; otherwise it parks at finalize and
    is returned to review (`requeue --stage review`) for re-approval. A
    ticket parked at finalize itself is refused on a lane with a review
    stage: `approve` never releases the terminal stage there. On a lane with
    no review stage, approving a large ticket parked at finalize's approval
    check records an operator approval bound to the branch head as it stands
    (nothing reviewed it, so you vouch for it) and prints that head; the row
    stays parked until `requeue --stage finalize` ships it (#2779).

    On success, a leftover routed-result session for the ticket -- one that
    already routed its result but was never completed because background
    work was still running -- is closed once its worker is confirmed gone
    from the daemon roster. A session that an occupied row still binds, or
    whose background work is still draining, is left running and named on
    stderr. If the stop cannot be confirmed the command exits non-zero AFTER
    the approval took effect: the ticket is approved and its row released,
    so do not re-run `approve` (the row is already PENDING and a retry never
    reaches the close); close the session with the `cw spawn close
    --confirmed-dead <id>` line the message prints once the worker is gone.
    Any caller that is not a dispatch worker -- the orchestrator session
    included -- closes such a session; the unattended approvals (auto-adopt
    gate recipe, `drain`, `auto_fix_ci`) do not.

    Refused inside a dispatch worker (the check `cw dev-queue resolve` and
    `cw review settle` apply): an approval is evidence a worker must not mint
    for its own run (#2776). `revoke-plan-approval` stays callable by the
    plan-stage worker.

    A PLAN-stage approval also prints a short comment for the ticket: the
    plan-approved marker, bound to the approved draft's fingerprint when one is
    recorded (<!-- auto-dev-plan-approved: <sha> -->), and the
    <!-- cw-agent-authored --> provenance marker. This command posts and
    queues nothing; post the printed text with your tracker's own tool. The
    comment is audit-only: nothing reads it back as approval evidence, which
    lives on the dev-queue row.

    A PLAN-stage approve warns on stderr when the GitHub ticket body changed
    after the plan stage last evaluated it. The warning is advisory and never
    blocks. The safe order for a body edit is: edit the body, run `requeue
    --stage plan` while the ticket is parked, then approve.

    --scope-drift approves operator-directed scope growth that the IMPL-stage
    scope-conformance gate (check_plan_scope_conformance.py) would otherwise
    block as plan_scope_drift — typically files a review-round direction asked
    for. The approval records a grant of exact paths, bound to the branch head,
    the repository, the review policy and the plan of record, and applies only
    to a row parked with blocked_reason plan_scope_drift. A later IMPL dispatch
    re-uses the grant only while it still verifies (the head is still an
    ancestor of HEAD, and the binding has not changed); only paths the grant
    does not cover are presented again. A regress into PLAN drops the grants.

    --override-must-fix records an operator decision to ship past a codex
    background review's MUST_FIX park (blocked_reason codex_must_fix_findings),
    or past the confirm round after a repo review engine pass (blocked_reason
    review_confirm_must_fix, #3042), whose saved round verdict it reads and
    whose convergence ledger it converges. It is bound to the verdict's
    reviewed commit and its exact MUST_FIX findings, audited with --reason,
    and stamp-only: run `cw dev-queue requeue --stage finalize` afterward.
    It also records an operator review approval bound to that commit, so a
    large ticket passes finalize's approval check while HEAD stays on it.
    FINALIZE refuses it if a new review round or a moved HEAD no longer
    matches. Distinct from `cw review settle`, which only suppresses a finding
    in a future review round.
    """
    refuse_inside_dispatch_worker(_APPROVE_IN_WORKER_MSG)
    _raise_on_exclusive_flags(
        scope_drift=scope_drift,
        override_must_fix=override_must_fix,
    )
    expected = _scope_grant_expectation(
        scope_drift, expected_head, expected_park, infer_client=client is None
    )
    # #2729: before any of the three write paths below.
    warn_if_dispatch_loop_stale()
    if override_must_fix:
        if override_reason is None:
            msg = "--override-must-fix requires --reason"
            raise click.UsageError(msg)
        resolved = resolve_client(ticket_id, load_orchestrator_config(), client)
        settle_lagging_row(ticket_id, resolved)
        _approve_must_fix_override(ticket_id, resolved, override_reason)
        return
    if scope_drift is not None:
        _approve_scope_drift(ticket_id, client, scope_drift, expected)
        return
    config = load_orchestrator_config()
    resolved = resolve_client(ticket_id, config, client)
    outcome = settle_lagging_row(ticket_id, resolved)
    _raise_if_settled_into_human_gate(outcome)
    # bounded=True (#2501): operator command. settle_lagging_row (#2692) may
    # first route this row's recorded sentinel under its OWN bounded lock (the
    # routing the dispatch loop would apply); a timeout here leaves the row
    # parked where the loop would have put it, a clean retry. The routed-orphan
    # close (#2517) runs after the transition.
    # #4042: the signer of an adopted plan is resolved before the queue lock.
    result = approve_ticket(
        ticket_id,
        resolved,
        bounded=True,
        signer=resolve_plan_signer(ticket_id, resolved),
    )
    if result.get(REVIEW_LESS_RELEASE_KEY):
        _echo_review_less_release(ticket_id, resolved, result)
        return
    # #2311: advisory only -- the approval already landed. approve_ticket
    # recorded the audit event itself; the CLI just surfaces the warning.
    body_drift_warning = result[BODY_DRIFT_WARNING_KEY]
    if body_drift_warning:
        click.echo(body_drift_warning, err=True)
    record_event(
        OrchestratorEventType.TICKET_APPROVED,
        {
            "ticket_id": ticket_id,
            "client": resolved,
            "from_stage": result["from_stage"],
            "to_stage": result["to_stage"],
            "awaiting_signoff": result["awaiting_signoff"],
            "plan_requeued": result["plan_requeued"],
        },
    )
    if result["awaiting_signoff"]:
        click.echo(
            f"Approved {ticket_id} ({resolved}): parked at"
            f" {result['from_stage']} awaiting operator signoff before it ships."
            " Run 'approve' again to clear the gate."
        )
    elif (requeue_note := _plan_requeue_note(ticket_id, resolved, result)) is not None:
        click.echo(requeue_note)
    elif result["plan_requeued"]:
        click.echo(
            f"Approved {ticket_id} ({resolved}): plan not yet quality-reviewed"
            " — re-queued at plan stage to run Plan Quality Review."
            " Re-run auto-dev-plan (or dispatch) to proceed. The approval"
            " is recorded on the dev-queue row (plan_approved_at +"
            " plan_approved_fingerprint), bound to the draft as it stands now;"
            " the re-dispatched plan stage accepts it while that draft is"
            " unchanged, or while no operator comment postdates the approval."
            " A changed draft with a newer operator comment re-parks"
            " plan_pending_approval, quoting both fingerprints."
        )
    else:
        promoted_note = (
            " (promoted the approved .cw/plan-draft.md to .cw/plan.md)"
            if result[PLAN_PROMOTED_KEY]
            else ""
        )
        click.echo(
            f"Approved {ticket_id} ({resolved}):"
            f" {result['from_stage']} -> {result['to_stage']}{promoted_note}"
        )
    _echo_review_approval(ticket_id, resolved, result)
    if result.get(AUDIT_EVENT_RECORDED_KEY) is False:
        click.echo(
            f"Approval recorded for {ticket_id} ({resolved}), but its audit"
            " event was not written (see the log); the approval stands.",
            err=True,
        )
    # After the whole confirmation chain and before the orphan close, so a
    # close failure still shows the row. The comment prints after the close,
    # which echoes to stdout and must not follow the agent marker; ``finally``
    # keeps the comment on a failed close.
    echo_resulting_row(ticket_id, resolved)
    try:
        _close_orphans_after_approve(ticket_id, resolved, config, command="approve")
    finally:
        _emit_plan_approved_comment(result)
