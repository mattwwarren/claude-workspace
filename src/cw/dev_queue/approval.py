"""Dev-queue approval gates: plan/review approval + operator-signoff clearing.

Extracted from the flat ``cw.dev_queue`` module (#1318, part 2). Owns the
approve-gate entry point (``approve_ticket``), its lock-free body
(``_approve_ticket_locked``) shared with the RFC 0009 gate-recipe act phase,
and the physical-row resolver (``_resolve_approval_target``). The
``plan_scope_drift`` grant (``approve_scope_drift_ticket``, #2337) moved to
``scope_drift`` (#2719), which imports ``_resolve_approval_target`` from here;
this module never imports it back.

Layering: imports ``crud`` (``_find_ticket`` / ``_APPROVABLE_STATUSES``) and
``lifecycle`` (the transition + stage-advance helpers) at module level. The
``dev_queue ↔ dispatch`` cycle break — ``_should_gate_for_signoff``,
``_should_force_hold_finalize``, and (#1617) ``_resolve_scope_tier`` /
``_extract_scope_tier`` — stays a function-level deferred import inside
``_approve_ticket_locked``. ``_not_at_approval_gate`` lives in the leaf
``gates`` module (#2692), which also holds the single definition of the
``"approval_gate"`` string, so no deferred ``cw.dispatch`` import is needed
for it. Refusals name the row's legal next command through ``next_commands``
(``refusal_suffix``) and ``refusal`` (``refusal_hint`` and
``refusal_suffix_for_stages``), imported at module level: neither imports
``approval`` back.
"""

from __future__ import annotations

import functools
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cw.config import get_client
from cw.dev_queue.approval_audit import _save_approval_and_audit
from cw.dev_queue.crud import _APPROVABLE_STATUSES, _find_ticket
from cw.dev_queue.dispositions import (
    SIGNOFF_GATE_DISPOSITION,
    STAGE_STOP_HELD_DISPOSITION,
)
from cw.dev_queue.gates import _not_at_approval_gate
from cw.dev_queue.lifecycle import (
    _advance_task_pointer,
    _plan_is_reviewed,
    _reset_for_same_stage_requeue,
    _stamp_review_approval,
    _tracker_allows_github_fetch,
    transition_task_status,
)
from cw.dev_queue.next_commands import dev_queue_command, is_human_kept_gate
from cw.dev_queue.plan_ledger_gate import PLAN_LEDGER_PENDING_KEY, plan_ledger_holds
from cw.dev_queue.plan_promotion import DEV_QUEUE_APPROVE_ACTOR, promote_plan_draft
from cw.dev_queue.plan_signing import _stamp_plan_approval, settle_plan_signature
from cw.dev_queue.refusal import (
    refusal_hint,
    refusal_suffix_for_stages,
    removal_loss_sentence,
)
from cw.dev_queue.review_less_release import (
    is_review_less_release,
    release_review_less_park,
)
from cw.dev_queue.storage import _lock, load_dev_queue, save_dev_queue
from cw.events import record_event
from cw.exceptions import ApproveGateError
from cw.gh import FETCH_COMMENTS_TIMEOUT, fetch_issue_body
from cw.models import (
    PLAN_APPROVED_FINGERPRINT_KEY,
    PLAN_DRAFT_FINGERPRINT_KEY,
    PLAN_PROMOTED_KEY,
    OrchestratorEventType,
    QueueItemStatus,
    Stage,
)
from cw.models.enums import stage_position
from cw.models.scope_recovery import awaits_plan_signature
from cw.plan_fingerprint import (
    PLAN_DRAFT_RELATIVE_PATH,
    compute_body_sha,
    extract_persisted_body_sha,
)
from cw.stage_stops import is_stage_stopped
from cw.worktree import _git_dir, resolve_task_worktree

if TYPE_CHECKING:
    from cw.models import ClientConfig, DevQueueStore, Session, TicketTask
    from cw.models.gate_release import GateRelease


_log = logging.getLogger(__name__)

BODY_DRIFT_WARNING_KEY = "body_drift_warning"
"""Advisory :func:`approve_ticket` result key (#2311).

A ready-to-print warning when the ticket body changed since the plan stage
last evaluated it (the ``body_sha`` persisted in ``.cw/plan-draft.md``'s
``plan-stage-last-evaluated`` marker no longer matches the live body), else
None. Not a persisted ``TicketTask`` field, so it lives here rather than in
``cw.models.tasks`` beside ``PLAN_APPROVED_FINGERPRINT_KEY``.
"""
_BODY_SHA_DISPLAY_LEN = 12

# :func:`approve_ticket` result keys (#2767): the review approval THIS call
# recorded (``_stamp_review_approval``), both None when it recorded none.
REVIEW_APPROVER_KIND_KEY = "review_approver_kind"
REVIEW_APPROVED_SHA_KEY = "review_approved_sha"
# False iff the approval persisted but its gate-release audit event did not
# (#2767): the row is the authority finalize reads, the event is best-effort.
AUDIT_EVENT_RECORDED_KEY = "audit_event_recorded"
# True iff THIS call was the #2779 review-less release; absent otherwise.
REVIEW_LESS_RELEASE_KEY = "review_less_release"
# True iff THIS call re-queued planning for a returned plan it could not sign
# (#4042); absent otherwise.
RETURNED_PLAN_UNSIGNED_KEY = "returned_plan_unsigned"
# True iff an operator stop before the next stage declined THIS automatic call
# (#4420): the row is untouched. Absent otherwise.
STAGE_STOP_HELD_KEY = "stage_stop_held"


def approve_ticket(
    ticket_id: str,
    client_name: str,
    *,
    bounded: bool = False,
    signer: str | None = None,
) -> dict[str, str | bool | None]:
    """Approve a plan/review approval gate, or clear an operator-signoff gate.

    Two distinct gates share this entry point (GitHub #990):
      - BLOCKED_ON_USER: the existing plan_pending_approval/review_pending_approval
        approval gate. Validates the owning session's last_result. When the
        ticket is at Stage.REVIEW and the resolved signoff policy requires an
        operator signoff, this approval re-routes the ticket to
        AWAITING_OPERATOR_SIGNOFF instead of advancing straight to FINALIZE --
        a second, explicit `approve` clears it.
      - AWAITING_OPERATOR_SIGNOFF: a ticket already parked for signoff (by
        dispatch's staged-decision routing, or by the re-route above). No
        session/last_result validation -- clears via ``_clear_signoff_gate``.

    Returns dict with from_stage, to_stage, ticket_id, client, awaiting_signoff
    (True iff *this* call parked the ticket at AWAITING_OPERATOR_SIGNOFF
    rather than advancing/completing it), plan_requeued (True iff *this*
    call re-parked a PLAN-stage ticket at Stage.PLAN/PENDING instead of
    advancing to IMPL, because the plan-of-record was not yet quality-
    reviewed -- see GitHub #968; always present, False on every other path),
    finalize_held (RFC 0011 A3, #1160; always False on this entry point,
    which is the human release path -- see ``_approve_ticket_locked``),
    plan_approved_fingerprint (#2102; the draft fingerprint this approval is
    bound to, read from the approving session's sentinel -- None on every
    non-PLAN path and whenever the sentinel carried no fingerprint), and
    plan_promoted (#2342; True iff *this* call's direct plan->impl advance
    promoted ``.cw/plan-draft.md`` to ``.cw/plan.md`` -- always present, False
    on every other path and when there was no draft to promote), and
    body_drift_warning (#2311, ``BODY_DRIFT_WARNING_KEY``; a ready-to-print
    warning when a PLAN-stage approval finds the GitHub ticket body changed
    since the plan stage last evaluated it -- the drift never blocks and
    never mutates the row; on a mismatch the
    ``PLAN_APPROVAL_BODY_DRIFT_WARNED`` audit event is recorded before
    anything is persisted -- None on every other path and whenever there is
    nothing to compare), and review_approver_kind / review_approved_sha
    (#2767, ``REVIEW_APPROVER_KIND_KEY`` / ``REVIEW_APPROVED_SHA_KEY``; the
    review approval *this* call recorded on the row -- ``"operator"`` here and
    the sentinel's ``review.reviewed_sha`` on a REVIEW-stage advance or
    signoff re-route, the SHA None when the sentinel carried none; both None
    on every other path, the signoff clear included).

    *signer* is the operator login that signs the plan of an adopted row at
    PLAN (#4042, ``plan_signing.resolve_plan_signer``). A row holding a
    returned plan is approved only by signing it; when that plan is not
    reviewed the call re-queues planning, signs nothing and adds
    ``returned_plan_unsigned=True``.

    On a lane with no review stage a finalize Step 4.0 approval park is not
    refused at the terminal stage: ``cw.dev_queue.review_less_release`` binds
    an operator approval to the worktree HEAD and leaves the row parked
    (#2779); the result adds ``review_less_release=True``.

    Raises:
        ApproveGateError: if ticket is not at either gate, session is missing,
            last_result is absent, last_result status is not an approval gate,
            the row is at its pipeline's terminal stage (outside the
            review-less release), the release could not read the worktree
            HEAD, promoting the plan
            draft failed on I/O, or recording the body-drift audit event
            failed (nothing is recorded).
        CwError: if no matching task is found.
    """
    with _lock(bounded=bounded):
        # operator_initiated=True: this entry point IS the human `cw dev-queue
        # approve` path, the one caller authorised to release an RFC 0011 A3
        # force hold (#1160).
        return _approve_ticket_locked(
            ticket_id, client_name, operator_initiated=True, signer=signer
        )


def revoke_plan_approval(
    ticket_id: str,
    client_name: str,
    *,
    resolutions_source: str = "step_1a.0b",
    reason: str = "preflight_resolutions_delta",
    bounded: bool = False,
) -> dict[str, str | bool | None]:
    """Clear both durable PLAN approval fields for a resolutions revision.

    This is deliberately a separate mutation from ``requeue``: the resumed
    plan worker may still be RUNNING, while the approval must be revoked under
    the dev-queue lock before a later dispatch can consume stale evidence.

    Event-first ordering (no rollback machinery, #2394): the audit event is
    recorded BEFORE the row is mutated. If recording raises, nothing has been
    mutated and the error propagates -- the row is untouched, so there is
    nothing to roll back. If the subsequent ``save_dev_queue`` raises, that
    also propagates, but no compensating write is needed: the in-memory row
    still shows the old approval, while the plan draft it was bound to has
    already been revised, so the approval's fingerprint no longer matches
    (#2102's fingerprint-binding rule) and the stale approval can never be
    consumed. The already-recorded event is then a truthful record that a
    revocation was attempted; an ERROR log line naming the ticket is the only
    other trace needed.
    """
    with _lock(bounded=bounded):
        store = load_dev_queue()
        task = _find_ticket(store, ticket_id, client_name)
        had_approval = (
            task.plan_approved_at is not None
            or task.plan_approved_fingerprint is not None
        )
        previous_fingerprint = task.plan_approved_fingerprint
        if not had_approval:
            return {
                "ticket_id": ticket_id,
                "client": client_name,
                "cleared": False,
                "previous_fingerprint": previous_fingerprint,
            }

        # Keep the event-first record-and-clear sequence serialized under the
        # dev-queue lock: an approval change must not race the audit event.
        audit_payload = {
            "ticket_id": ticket_id,
            "client": client_name,
            "previous_fingerprint": previous_fingerprint,
            "revoked_at": datetime.now(UTC).isoformat(),
            "initiating_service": "cw dev-queue revoke-plan-approval",
            "resolutions_source": resolutions_source,
            "reason": reason,
        }
        record_event(
            OrchestratorEventType.PLAN_APPROVAL_REVOKED,
            audit_payload,
            correlation_id=ticket_id,
        )

        task.plan_approved_at = None
        task.plan_approved_fingerprint = None
        task.plan_signature = None
        try:
            save_dev_queue(store)
        except Exception:
            _log.error(
                "plan approval save failed for %s/%s after"
                " PLAN_APPROVAL_REVOKED was recorded; row still shows the"
                " old approval, but its fingerprint no longer matches the"
                " revised draft, so it can never be consumed",
                client_name,
                ticket_id,
                exc_info=True,
            )
            raise
    return {
        "ticket_id": ticket_id,
        "client": client_name,
        "cleared": True,
        "previous_fingerprint": previous_fingerprint,
    }


def _resolve_approval_target(
    store: DevQueueStore,
    ticket_id: str,
    client_name: str,
    resolved_task: TicketTask | None,
) -> TicketTask:
    """Select the physical row :func:`_approve_ticket_locked` acts on.

    ``resolved_task is None`` (public ``approve_ticket`` / CLI / API path): fall
    back to :func:`_find_ticket`'s status-pooled newest-wins resolution.

    ``resolved_task`` supplied (RFC 0009 gate-recipe path, #1083): the caller has
    ALREADY validated a specific physical row and must not have the mutation
    re-resolved to a different duplicate. Re-locate that exact row inside this
    freshly-loaded ``store`` by stable identity ``(ticket_id, client,
    created_at)`` -- ``created_at`` is set once at construction, never mutated by
    a transition, and round-trips through ``model_dump_json``/``model_validate``.
    Belt-and-suspenders: the matched row's status must equal the status the
    caller validated (not merely "any approvable status"), else the caller's
    premise no longer holds and we fail closed rather than clear a gate we never
    checked.

    Raises:
        ApproveGateError: if ``resolved_task`` is supplied but its identity is
            no longer present, or the matched row's status diverged from the
            validated status.
    """
    if resolved_task is None:
        return _find_ticket(store, ticket_id, client_name)
    for t in store.tasks:
        if (
            t.ticket_id == resolved_task.ticket_id
            and t.client == resolved_task.client
            and t.created_at == resolved_task.created_at
        ):
            if t.status != resolved_task.status:
                msg = (
                    f"Cannot approve ticket '{ticket_id}': resolved row status"
                    f" is {t.status.value!r}, expected"
                    f" {resolved_task.status.value!r} (the status the caller"
                    " validated)."
                )
                raise ApproveGateError(msg)
            return t
    msg = (
        f"Cannot approve ticket '{ticket_id}': the resolved row is no longer"
        " present in the dev queue."
    )
    raise ApproveGateError(msg)


def _gate_release_scope_routing(
    task: TicketTask, session: Session
) -> dict[str, str | None]:
    """The dispatch-resolved fields of the gate-release audit event (#1617, D4)."""
    from cw.dispatch import _RULE_GATE_RELEASE, _extract_scope_tier, _resolve_scope_tier

    return {
        "sentinel_tier": _extract_scope_tier(session.last_result),
        "resolved_tier": _resolve_scope_tier(session.last_result, task),
        "rule": _RULE_GATE_RELEASE,
    }


def _promote_plan_draft_on_direct_advance(
    task: TicketTask,
    client_cfg: ClientConfig,
    *,
    plan_reviewed: bool | None,
    session: Session,
) -> bool:
    """Promote the approved plan draft on the direct plan->impl advance (#2342).

    Only the public/CLI path (``plan_reviewed is None``) promotes: the trusted
    gate-recipe caller passes ``plan_reviewed=True`` for an auto-adopted plan
    and never approved a draft. Extracted from ``_approve_ticket_locked`` to
    keep that function under the PLR0915 statement ceiling, like its sibling
    helpers above. Runs before ``_advance_task_pointer`` and
    ``save_dev_queue``, so a raised ``ApproveGateError`` records nothing.
    """
    if task.stage != Stage.PLAN or plan_reviewed is not None:
        return False
    # #4042: a returned plan just signed binds a matching draft to the
    # signature, not to the sentinel, whose fingerprint may be null.
    signed = task.plan_hold.signed_fingerprint if task.plan_hold else None
    raw_fingerprint = signed or (session.last_result or {}).get(
        PLAN_DRAFT_FINGERPRINT_KEY
    )
    expected_fingerprint = raw_fingerprint if isinstance(raw_fingerprint, str) else ""
    return promote_plan_draft(
        task,
        client_cfg,
        expected_fingerprint=expected_fingerprint,
    )


def _read_persisted_body_sha(task: TicketTask, client_cfg: ClientConfig) -> str | None:
    """Return the ``body_sha`` the plan stage last persisted for *task* (#2311).

    Read from the worktree's ``.cw/plan-draft.md`` BEFORE the approve branch
    chain runs, because the direct plan->impl advance promotes (and deletes)
    that draft. Every miss -- no resolvable worktree, no draft, a read or
    decode failure, no ``plan-stage-last-evaluated`` marker -- is None, which
    skips the drift check entirely (fail-open, matching
    ``lifecycle._local_plan_body``'s read idiom).
    """
    wt_path = resolve_task_worktree(task, client_cfg)
    if wt_path is None:
        return None
    try:
        draft_text = (wt_path / PLAN_DRAFT_RELATIVE_PATH).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return extract_persisted_body_sha(draft_text)


def _body_drift_message(
    task: TicketTask, persisted_body_sha: str, live_body_sha: str
) -> str:
    """Build the operator-facing :data:`BODY_DRIFT_WARNING_KEY` text (#2311).

    The approval has already been recorded when this prints, and ``requeue``
    refuses the now-PENDING row, so the requeue command is named as the safe
    order for the next body edit rather than as an undo.
    """
    consequence = (
        "the re-dispatched plan stage re-evaluates the edited body and may"
        " re-park at plan_pending_approval"
        if task.stage == Stage.PLAN
        else "the approved plan, drafted against the old body, advances to"
        f" {task.stage.value} as-is"
    )
    requeue = (
        f"cw dev-queue requeue {task.ticket_id} --client {task.client} --stage plan"
    )
    return (
        f"Warning: the body of ticket {task.ticket_id} changed after the plan"
        " stage last evaluated it (persisted body_sha"
        f" {persisted_body_sha[:_BODY_SHA_DISPLAY_LEN]}, live body_sha"
        f" {live_body_sha[:_BODY_SHA_DISPLAY_LEN]}). The approval was recorded,"
        f" but {consequence}. Safe order for a body edit: edit the body, run"
        f" `{requeue}` while the ticket is still parked, then approve."
    )


def _record_body_drift(
    task: TicketTask, client_cfg: ClientConfig
) -> tuple[str, str] | None:
    """Detect ticket-body drift and record its audit event, event-first (#2311).

    Skipped (None) when nothing was persisted to compare
    (:func:`_read_persisted_body_sha`), when the client's
    tracker is positively non-GitHub (``_tracker_allows_github_fetch``'s
    fail-open polarity -- ``fetch_issue_body`` is ``gh``-only), and when the
    fetch fails. On a mismatch, records ``PLAN_APPROVAL_BODY_DRIFT_WARNED``
    and returns ``(persisted_body_sha, live_body_sha)`` for the caller's
    warning text. The drift itself never blocks the approval.

    Event-first ordering (no rollback machinery, mirroring
    ``revoke_plan_approval``, #2394): the caller runs this after stamping the
    approval in memory -- so ``task.plan_approved_fingerprint`` is the value
    this approval binds -- but BEFORE promoting the plan draft or calling
    ``save_dev_queue``. If recording raises, nothing has been written, so the
    approval aborts with ``ApproveGateError`` and the row stays parked. If a
    later step (promotion or ``save_dev_queue``) raises after the append, the
    event stands while the approval never persisted: a phantom audit record,
    the documented accepted risk. It truthfully records that a drifted
    approval was attempted, and the still-parked row re-runs this check on
    the next ``approve``.
    """
    persisted_body_sha = _read_persisted_body_sha(task, client_cfg)
    if persisted_body_sha is None or not _tracker_allows_github_fetch(client_cfg):
        return None
    body = fetch_issue_body(
        task.ticket_id, FETCH_COMMENTS_TIMEOUT, cwd=_git_dir(client_cfg)
    )
    if body is None:
        return None
    live_body_sha = compute_body_sha(body)
    if live_body_sha == persisted_body_sha:
        return None
    event_type = OrchestratorEventType.PLAN_APPROVAL_BODY_DRIFT_WARNED
    try:
        record_event(
            event_type,
            {
                "ticket_id": task.ticket_id,
                "client": task.client,
                "persisted_body_sha": persisted_body_sha,
                "live_body_sha": live_body_sha,
                "plan_approved_fingerprint": task.plan_approved_fingerprint,
                "actor": DEV_QUEUE_APPROVE_ACTOR,
            },
            correlation_id=task.ticket_id,
        )
    except Exception as exc:
        # Why: event-first, as in revoke_plan_approval (#2394). Nothing has
        # been promoted or saved yet, so aborting persists nothing. Every
        # failure class aborts: swallowing one would land an approval whose
        # audit trail silently lacks its drift record.
        _log.error(
            "approve: could not record %s for %s/%s; aborting the approval,"
            " nothing was recorded",
            event_type.value,
            task.client,
            task.ticket_id,
            exc_info=True,
        )
        msg = (
            f"Cannot approve ticket {task.ticket_id!r}: recording the"
            f" {event_type.value} audit event failed"
            f" ({exc.__class__.__name__}: {exc}). Nothing was recorded; fix the"
            " events inbox, then re-run approve."
        )
        raise ApproveGateError(msg) from exc
    return persisted_body_sha, live_body_sha


def _raise_stage_not_in_pipeline(
    ticket_id: str, task: TicketTask, stages: list[Stage], client_name: str
) -> None:
    """Raise ``ApproveGateError`` for a stage absent from the resolved pipeline.

    Extracted to keep ``_approve_ticket_locked`` under ruff's PLR0915
    statement-count gate -- the message names the lane and its resolved
    stages so a lane pipeline.stages override is never silently reported as
    a client-default mismatch (#2216).
    """
    msg = (
        f"Cannot approve ticket '{ticket_id}':"
        f" stage {task.stage!r} not in pipeline for lane {task.lane!r} of"
        f" client {client_name!r}. Lane pipeline stages: {stages}."
        " No approve or `requeue --stage` can act on it until the lane pipeline"
        " includes that stage; fix the lane's pipeline.stages, or run"
        f" `{dev_queue_command('remove', task)}` and re-add the ticket."
        f" {removal_loss_sentence(task)} A plain `requeue` re-runs the current stage."
    )
    raise ApproveGateError(msg)


def _raise_if_not_at_approval_gate(
    ticket_id: str, session: Session, task: TicketTask, stages: list[Stage]
) -> None:
    """Raise ``ApproveGateError`` unless *task* is at an approval gate.

    Extracted to keep ``_approve_ticket_locked`` under ruff's PLR0915
    statement-count gate, like ``_raise_stage_not_in_pipeline`` above.
    *stages* is the row's resolved pipeline: its position makes the refusal's
    human-gate command read "release ... and ship" at the terminal stage
    (#2760), and whether it has a finalize stage decides if a ship step is
    listed (#2765).
    """
    if not _not_at_approval_gate(session, task):
        return
    actual = session.last_result.get("status") if session.last_result else None
    msg = (
        f"Cannot approve ticket '{ticket_id}': not at an approval gate"
        f" (disposition={task.disposition!r}, last_result status={actual!r})."
        " Expected disposition 'approval_gate', 'finalize_gate_held' or"
        " 'stage_stop_held', or"
        " last_result status one of: plan_pending_approval,"
        " review_pending_approval."
        f"{refusal_suffix_for_stages(task, session, stages)}"
    )
    raise ApproveGateError(msg)


def _raise_if_terminal_stage(
    ticket_id: str, session: Session, task: TicketTask, stages: list[Stage]
) -> None:
    """Raise ``ApproveGateError`` when *task* is at its pipeline's last stage.

    Shared by ``approve`` and ``--approve`` plan resolution; the refusal names
    the requeue ``show`` lists there (#2760). Raise-only, on both terminal
    positions: the #2779 review-less release is a separate, approve-only
    branch in ``_approve_ticket_locked`` that runs before this guard.
    """
    if not stage_position(task.stage, stages).is_terminal:
        return
    suffix = refusal_suffix_for_stages(task, session, stages, skip="approve")
    msg = (
        f"Cannot approve ticket '{ticket_id}':"
        f" already at terminal stage {task.stage!r}.{suffix}"
    )
    raise ApproveGateError(msg)


def _no_plan_approval_result(
    ticket_id: str, client_name: str, from_stage: str, to_stage: str
) -> dict[str, str | bool | None]:
    """The result of an approve that neither advanced past nor approved a plan.

    The signoff clear and the #2779 review-less release. Never the row's
    stored plan fingerprint: this call stamped no plan approval, so reporting
    one would credit it with a binding an earlier PLAN approval made; there is
    no draft to have promoted and no body drift to warn about. No review
    approval either: the signoff clear stamps none (#2767, a re-routed row was
    stamped by the approve that parked it), and the release overrides these.
    """
    return {
        "from_stage": from_stage,
        "to_stage": to_stage,
        "ticket_id": ticket_id,
        "client": client_name,
        "awaiting_signoff": False,
        "plan_requeued": False,
        "finalize_held": False,
        PLAN_APPROVED_FINGERPRINT_KEY: None,
        PLAN_PROMOTED_KEY: False,
        BODY_DRIFT_WARNING_KEY: None,
        REVIEW_APPROVER_KIND_KEY: None,
        REVIEW_APPROVED_SHA_KEY: None,
    }


def _review_less_release_result(
    store: DevQueueStore, task: TicketTask, client_name: str, client_cfg: ClientConfig
) -> dict[str, str | bool | None]:
    """Run the #2779 review-less release and report the head it bound.

    The row stays parked at FINALIZE for the operator's finalize requeue.
    """
    head = release_review_less_park(store, task, client_name, client_cfg)
    stage = task.stage.value
    return {
        **_no_plan_approval_result(task.ticket_id, client_name, stage, stage),
        REVIEW_APPROVER_KIND_KEY: "operator",
        REVIEW_APPROVED_SHA_KEY: head,
        AUDIT_EVENT_RECORDED_KEY: True,
        REVIEW_LESS_RELEASE_KEY: True,
    }


def _clear_signoff_gate(
    task: TicketTask, stages: list[Stage], client: ClientConfig
) -> None:
    """Clear an operator-signoff gate parked on *task*, advancing the pipeline.

    The gate was parked *before* the terminal/non-terminal advance decision
    was made (dispatch's ``_stage_advance_unchecked`` was skipped in favor of
    the park), so this helper makes that decision now: complete at the
    pipeline's terminal stage, otherwise advance the stage pointer -- mirrors
    ``_stage_advance_unchecked``'s branch shape. Mutates task in place.
    See GitHub #990.

    Not gated by the RFC 0011 A3 force hold (#1160): the automatic gate-recipe
    reactor can never reach this function. Two independent facts combine to
    prove it, both checkable in place (not merely asserted):

    1. ``_approve_ticket_locked`` only calls this
       function from its own explicit
       ``if task.status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF:`` branch
       -- checked after task resolution and the approvability/stage guard
       clauses, but still before the ``operator_initiated``/force-hold branch
       below it is ever reached.
    2. The automatic reactor's candidates are produced by
       ``_detect_auto_approve_review`` and re-resolved by
       ``_find_blocked_task`` (both in ``cw.reconcile.gate_recipes``), and both
       filter on ``task.status == QueueItemStatus.BLOCKED_ON_USER`` -- the
       mutually exclusive status to (1)'s precondition.

    So the reactor can only ever invoke ``_approve_ticket_locked`` on a row
    whose status is ``BLOCKED_ON_USER``, which by (1) can never take the
    ``_clear_signoff_gate`` branch. Only the human ``approve_ticket`` path
    (which resolves an ``AWAITING_OPERATOR_SIGNOFF`` row) reaches here, so no
    ``operator_initiated`` threading is needed. For the same reason the advance
    always counts as an operator release of a stage stop (#4420).
    """
    if stage_position(task.stage, stages).is_terminal:
        transition_task_status(
            task, QueueItemStatus.COMPLETED, disposition=SIGNOFF_GATE_DISPOSITION
        )
    else:
        _advance_task_pointer(task, stages, client=client, operator_release=True)


def _clear_signoff_and_report(
    store: DevQueueStore,
    task: TicketTask,
    stages: list[Stage],
    ticket_id: str,
    client_cfg: ClientConfig,
) -> dict[str, str | bool | None]:
    """Clear an operator-signoff gate and save (PLR0915 extraction)."""
    from_stage = task.stage.value
    _clear_signoff_gate(task, stages, client_cfg)
    save_dev_queue(store)
    return _no_plan_approval_result(
        ticket_id, client_cfg.name, from_stage, task.stage.value
    )


def next_stage_stopped(
    task: TicketTask,
    client_cfg: ClientConfig | None,
    stages: list[Stage] | None = None,
) -> bool:
    """True iff an operator stop guards the stage after *task*'s (#4420).

    The one test behind the automatic-approve no-op and the gate recipe that
    skips such a row. False for an unknown client, or when *task*'s stage is
    last in, or absent from, its pipeline. *stages* is resolved when omitted.
    """
    if client_cfg is None:
        return False
    if stages is None:
        from cw.executor import resolve_pipeline_stages

        stages = resolve_pipeline_stages(task, client_cfg)
    if task.stage not in stages[:-1]:
        return False
    next_stage = stages[stages.index(task.stage) + 1]
    return is_stage_stopped(client_cfg, task.lane, next_stage)


def _automatic_stop_result(
    task: TicketTask,
    stages: list[Stage],
    client_cfg: ClientConfig,
    *,
    operator_initiated: bool,
) -> dict[str, str | bool | None] | None:
    """The no-op result when an automatic approve meets a stage stop (#4420).

    ``None`` when the approve may go on: a person asked for it, or no operator
    stop guards the next stage. Nothing was stamped, saved or audited, so the
    result carries no audit key. *task* is never at the terminal stage here.
    """
    if operator_initiated or not next_stage_stopped(task, client_cfg, stages):
        return None
    stage = task.stage.value
    return {
        **_no_plan_approval_result(task.ticket_id, client_cfg.name, stage, stage),
        STAGE_STOP_HELD_KEY: True,
    }


def _approve_ticket_locked(
    ticket_id: str,
    client_name: str,
    *,
    resolved_task: TicketTask | None = None,
    plan_reviewed: bool | None = None,
    operator_initiated: bool = False,
    signer: str | None = None,
    release: GateRelease | None = None,
) -> dict[str, str | bool | None]:
    """Lock-free body of :func:`approve_ticket`.

    The caller MUST already hold ``dev_queue_lock()`` (``_lock``). Extracted
    from ``approve_ticket`` so an in-process caller that has *already* acquired
    the dev-queue lock — e.g. the RFC 0009 gate-recipe act phase
    (``cw.reconcile.gate_recipes``) — can invoke the approval mutation directly
    without a second acquisition of the same flock-based lock, which would
    self-deadlock (``_lock`` opens a fresh fd and blocks on ``LOCK_EX`` per
    call). All validation guards and return shape are identical to the public
    wrapper. See GitHub #1065.

    When ``resolved_task`` is supplied (RFC 0009 gate-recipe path, #1083) the
    mutation is pinned to the caller-validated physical row by stable identity
    rather than re-resolved via :func:`_find_ticket` -- see
    :func:`_resolve_approval_target`.

    ``plan_reviewed`` (GitHub #968) governs the PLAN-stage review-completeness
    gate: ``None`` (the public/CLI path's default) triggers a live
    :func:`_plan_is_reviewed` check (tracker-gated and worktree-resolving via
    the client config, so a Linear-tracked row never pays a doomed ``gh``
    call and a dispatch-driven row -- whose ``worktree_path`` is never
    stamped -- still finds its on-disk ``.cw/plan.md``); the trusted
    gate-recipe caller (``gate_recipes._act_auto_adopt_plan``) passes a bool
    explicitly so this function never re-fetches the plan-of-record itself
    (``test_fetch_not_recalled_during_act``).

    ``operator_initiated`` (RFC 0011 A3, GitHub #1160) records caller
    provenance for the proactive finalize hold. ``True`` means "a human typed
    ``cw dev-queue approve``" -- the one caller authorised to RELEASE an armed
    hold, so the force-hold check is skipped entirely and the call falls
    through to the unchanged signoff/plan/advance chain. Every automatic caller
    (the RFC 0009 gate-recipe reactor) simply omits the kwarg.

    The default direction is deliberately the fail-safe one, mirroring
    ``plan_reviewed``'s "trusted caller passes explicitly" shape but inverted:
    a caller that FORGETS the kwarg is treated as automatic and the ticket
    stays held. The opposite default would let a new call site silently ship a
    ticket its operator had explicitly asked to stop.

    When the hold fires, this function performs NO mutation at all -- the row
    is already parked and stays exactly as it is -- and reports
    ``finalize_held=True`` so the caller can emit its own correction event. An
    operator stop before the next stage (#4420) answers an automatic caller the
    same way, with ``stage_stop_held=True``; a human approve releases one stop.

    ``signer`` (#4042) is the operator login ``approve`` resolved before the
    lock. The advance branch passes it to ``settle_plan_signature``, which
    refuses a returned plan without it; recipes pass none. ``release`` (#4605)
    is a recipe's own record, saved on the row with a mutation that lands.

    On the direct plan->impl advance of the public/CLI path
    (``plan_reviewed is None``), an approved ``.cw/plan-draft.md`` is promoted
    to ``.cw/plan.md`` before the stage pointer moves (#2342), and reported
    as ``plan_promoted``. A promotion I/O failure raises before any mutation
    or ``save_dev_queue``, so the row stays parked and nothing is recorded.

    ``body_drift_warning`` (#2311) is computed only for an operator-initiated
    PLAN-stage approval: the persisted ``body_sha`` is read before the branch
    chain (promotion deletes the draft) and compared with the live GitHub
    body; a mismatch records ``PLAN_APPROVAL_BODY_DRIFT_WARNED`` event-first,
    before promotion and ``save_dev_queue`` (see :func:`_record_body_drift`).
    The drift never blocks and never mutates the row; automatic callers always
    get None.

    A REVIEW-stage release (direct advance or signoff re-route, never the
    ``finalize_held`` no-op) stamps the v48 review-approval record (#2767,
    :func:`_stamp_review_approval`): ``approver_kind`` follows
    ``operator_initiated`` (``"operator"`` / ``"recipe"``), bound to the
    sentinel's reviewed head. The result reports it under
    ``review_approver_kind`` / ``review_approved_sha`` (both None when this
    call stamped nothing) and the scope-routing event carries it. The row is
    saved first and the event is best-effort: ``audit_event_recorded`` is False
    when the event failed after the approval persisted (never rolled back).

    Raises:
        ApproveGateError: if ticket is not at either gate, session is missing,
            last_result is absent, last_result status is not an approval gate,
            (with ``resolved_task``) the validated row vanished or its status
            diverged from the validated status, promoting the plan draft
            failed on I/O, or recording the body-drift audit event failed.
        CwError: if no matching task is found.
    """
    from cw.config import load_state
    from cw.dispatch import (
        _park_signoff_gate,
        _should_force_hold_finalize,
        _should_gate_for_signoff,
    )
    from cw.executor import resolve_pipeline_stages

    store = load_dev_queue()
    task = _resolve_approval_target(store, ticket_id, client_name, resolved_task)

    if task.status not in _APPROVABLE_STATUSES:
        msg = (
            f"Cannot approve ticket '{ticket_id}': status is {task.status.value!r},"
            " expected BLOCKED_ON_USER or AWAITING_OPERATOR_SIGNOFF."
            " Use 'requeue' to re-run a stage."
            f"{refusal_hint(task)}"
        )
        raise ApproveGateError(msg)

    client_cfg = get_client(client_name)
    stages = resolve_pipeline_stages(task, client_cfg)

    if task.stage not in stages:
        _raise_stage_not_in_pipeline(ticket_id, task, stages, client_name)
    position = stage_position(task.stage, stages)

    if task.status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF:
        return _clear_signoff_and_report(store, task, stages, ticket_id, client_cfg)

    session = (
        load_state().find_by_name_or_id(task.session_id)
        if task.session_id is not None
        else None
    )
    if session is None:
        msg = (
            f"Cannot approve ticket '{ticket_id}': session not found"
            f" (session_id={task.session_id!r}). The session may have been"
            " cleaned up."
            # A human-kept gate is never requeued by an agent (#2692 R1).
            + (
                ""
                if is_human_kept_gate(task)
                else " Use 'requeue' to re-run the stage."
            )
            + refusal_suffix_for_stages(task, None, stages)
        )
        raise ApproveGateError(msg)

    _raise_if_not_at_approval_gate(ticket_id, session, task, stages)
    # #2779: approve-only, before the raise-only terminal guard.
    if is_review_less_release(
        task, session, position, operator_initiated=operator_initiated
    ):
        return _review_less_release_result(store, task, client_name, client_cfg)
    _raise_if_terminal_stage(ticket_id, session, task, stages)
    # A refusal here leaves nothing behind: it runs before any stamp or write.
    reviewed = functools.cache(
        lambda: (
            plan_reviewed
            if plan_reviewed is not None
            else _plan_is_reviewed(task, client_cfg)
        )
    )
    ledger_pending = task.stage == Stage.PLAN and plan_ledger_holds(
        task, client_cfg, reviewed=reviewed
    )
    held = _automatic_stop_result(
        task, stages, client_cfg, operator_initiated=operator_initiated
    )
    if held is not None:
        return held

    from_stage = task.stage.value
    # Stamped before the branch chain (which never touches these fields) so
    # the event-first body-drift audit below carries the bound fingerprint;
    # nothing is durable until save_dev_queue.
    stamped_fingerprint = _stamp_plan_approval(task, from_stage, session)
    # #2311: before the branch chain -- the direct advance below promotes (and
    # deletes) the draft carrying the persisted body_sha. Only the operator's
    # `cw dev-queue approve` runs the check.
    body_drift = (
        _record_body_drift(task, client_cfg)
        if operator_initiated and task.stage == Stage.PLAN
        else None
    )
    awaiting_signoff = False
    plan_requeued = False
    finalize_held = False
    plan_promoted = False
    # Three independent gates share this branch (#968, #1160):
    #  - REVIEW-scoped A3 force hold: a proactive "do not ship this
    #    unattended", checked FIRST and only for an automatic caller. It makes
    #    no mutation -- the row stays parked exactly as it is -- so an
    #    automatic approve degrades to a no-op instead of shipping the ticket.
    #  - REVIEW-scoped signoff gate: reroutes the review->FINALIZE advance to
    #    AWAITING_OPERATOR_SIGNOFF (RFC 0007's "gate a ticket before it
    #    ships"). Never touches the plan_pending_approval->IMPL advance.
    #  - PLAN-scoped review-completeness gate: reroutes the
    #    plan_pending_approval->IMPL advance to a same-stage requeue when the
    #    plan-of-record was never quality-reviewed (Large-scope plans park
    #    for scope approval before the ambiguity scan / quality review /
    #    persistence steps run) -- prevents Stage 2 from spawning against an
    #    empty .cw/plan.md with no signoff markers.
    if (
        task.stage == Stage.REVIEW
        and not operator_initiated
        and _should_force_hold_finalize(task, {client_name: client_cfg})
    ):
        finalize_held = True
    elif task.stage == Stage.REVIEW and _should_gate_for_signoff(
        task, {client_name: client_cfg}
    ):
        _park_signoff_gate(task)
        awaiting_signoff = True
    elif task.stage == Stage.PLAN and (
        ledger_pending
        # #4420: only a result dispatch would have advanced is held at a stop,
        # so sending it back for review would park it here again.
        or (task.disposition != STAGE_STOP_HELD_DISPOSITION and not reviewed())
    ):
        _reset_for_same_stage_requeue(task)
        plan_requeued = True
    else:
        # #4042: before promotion, which deletes the draft a signature reads.
        stamped_fingerprint = (
            settle_plan_signature(
                task,
                client_cfg,
                session,
                operator_initiated=operator_initiated,
                signer=signer,
            )
            or stamped_fingerprint
        )
        plan_promoted = _promote_plan_draft_on_direct_advance(
            task,
            client_cfg,
            plan_reviewed=plan_reviewed,
            session=session,
        )
        _advance_task_pointer(
            task, stages, client=client_cfg, operator_release=operator_initiated
        )
    review_stamp = _stamp_review_approval(
        task,
        from_stage,
        session,
        operator_initiated=operator_initiated,
        finalize_held=finalize_held,
        client_cfg=client_cfg,
    )
    to_stage = task.stage.value

    # #1617 (D4): persist the row and its gate-release audit through one helper.
    audit_event_recorded = _save_approval_and_audit(
        store,
        ticket_id,
        client_name,
        task,
        _gate_release_scope_routing(task, session),
        finalize_held=finalize_held,
        awaiting_signoff=awaiting_signoff,
        plan_requeued=plan_requeued,
        review_stamp=review_stamp,
        release=release,
    )

    return {
        "from_stage": from_stage,
        "to_stage": to_stage,
        "ticket_id": ticket_id,
        "client": client_name,
        "awaiting_signoff": awaiting_signoff,
        "plan_requeued": plan_requeued,
        "finalize_held": finalize_held,
        PLAN_APPROVED_FINGERPRINT_KEY: stamped_fingerprint,
        PLAN_PROMOTED_KEY: plan_promoted,
        # Built after the branch chain: the text depends on where the row went.
        BODY_DRIFT_WARNING_KEY: (
            _body_drift_message(task, *body_drift) if body_drift else None
        ),
        # #2767: what THIS call stamped, never the row's stored record.
        REVIEW_APPROVER_KIND_KEY: review_stamp[0] if review_stamp else None,
        REVIEW_APPROVED_SHA_KEY: review_stamp[1] if review_stamp else None,
        AUDIT_EVENT_RECORDED_KEY: audit_event_recorded,
        **(
            {RETURNED_PLAN_UNSIGNED_KEY: True}
            if plan_requeued and awaits_plan_signature(task)
            else {}
        ),
        **({PLAN_LEDGER_PENDING_KEY: True} if ledger_pending else {}),
    }
