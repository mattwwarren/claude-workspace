"""Plan approval stamping and returned-plan signing (#4042).

Owns ``_stamp_plan_approval`` (moved from ``approval``), the one writer of the
tracker-neutral plan-approval fact; the review check and ``approval_gate`` park
of a returned plan; the writers of ``TicketTask.plan_signature``; and the lane
check both need (:func:`plan_return_refusal`). Reads files only and never runs
a subprocess, so the park is safe wherever a sentinel is routed. Imports nothing
from ``approval``.
"""

from __future__ import annotations

import importlib
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final, NamedTuple

from cw.config import get_client
from cw.dev_queue.crud import _find_ticket
from cw.dev_queue.gates import APPROVAL_GATE_REASON
from cw.dev_queue.lifecycle import (
    _PLAN_SOUNDNESS_MARKER,
    _PLAN_SOUNDNESS_MARKER_VERSION,
    _PLAN_SPEC_MARKER,
    _PLAN_SPEC_MARKER_VERSION,
    _marker_version,
    transition_task_status,
)
from cw.dev_queue.next_commands import dev_queue_command, is_human_kept_gate
from cw.dev_queue.plan_station_evidence import native_stations_reviewed
from cw.dev_queue.scope_drift_guard import park_worktree
from cw.dev_queue.storage import load_dev_queue
from cw.events import record_event
from cw.exceptions import ApproveGateError, CwError
from cw.models import (
    PLAN_DRAFT_FINGERPRINT_KEY,
    OrchestratorEventType,
    QueueItemStatus,
    Stage,
)
from cw.models.scope_recovery import (
    PLAN_REVIEW_BACKENDS,
    STAGE_UNAVAILABLE_DISPOSITION,
    PlanSignature,
    awaits_plan_signature,
)
from cw.operator_identity import resolve_operator_login
from cw.plan_files import parse_plan_files_modified
from cw.plan_fingerprint import (
    PLAN_DRAFT_RELATIVE_PATH,
    compute_plan_draft_fingerprint,
    is_plan_draft_fingerprint,
)
from cw.review_engine.constants import CAUSE_BACKEND_UNSUPPORTED
from cw.scope_grants import review_policy_fingerprint

if TYPE_CHECKING:
    from cw.models import ClientConfig, Session, TicketTask
    from cw.models.scope_recovery import PlanSignatureHold, PlanSignatureMechanism


_log = logging.getLogger(__name__)

_PLAN_RELATIVE_PATH: Final = Path(".cw") / "plan.md"
_FINGERPRINT_DISPLAY_LEN: Final = 12


class PlanFile(NamedTuple):
    text: str
    fingerprint: str
    files: list[str]


class ReturnedPlanReview(NamedTuple):
    """The review reading of a held row's plan.

    ``fingerprint`` is set only when the plan may be signed; ``breadcrumbs``
    says what the operator does next either way.
    """

    fingerprint: str | None
    breadcrumbs: str


def plan_return_refusal(stages: list[Stage], plan_backend: str) -> str | None:
    """Why this lane cannot produce a reviewed returned plan, or None if it can.

    A declared PLAN stage is not enough: only the backends in
    ``PLAN_REVIEW_BACKENDS`` run the review stations.
    """
    if Stage.PLAN not in stages or Stage.IMPL not in stages[stages.index(Stage.PLAN) :]:
        return STAGE_UNAVAILABLE_DISPOSITION
    if plan_backend not in PLAN_REVIEW_BACKENDS:
        return CAUSE_BACKEND_UNSUPPORTED
    return None


def _stamp_plan_approval(
    task: TicketTask, from_stage: str, session: Session
) -> str | None:
    """Record the tracker-neutral plan-approval fact (schema v35/v36).

    Stamped on BOTH the #968 same-stage re-park and the direct advance, since
    either means the operator (or an enabled gate recipe) released this row's
    ``plan_pending_approval`` gate. ``spawn.py`` threads it into the worker's
    ``queue_metadata`` so ``auto-dev-plan.md``'s Checkpoint 1 can honor it as
    approval evidence on any tracker, with no comment involved. Runs before
    ``save_dev_queue`` so it lands in the same durable write as the status
    transition. Extracted from
    ``_approve_ticket_locked`` to keep that function under the PLR0915
    statement ceiling, like its sibling helpers above.

    The v36 companion ``plan_approved_fingerprint`` (#2102) is read from the
    approving session's sentinel and stamped in the same branch, binding the
    approval to the draft the operator actually read. Both writes are gated on
    the PLAN stage together: a fingerprint without a timestamp records an
    approval that never happened, and a timestamp without a fingerprint is the
    unbound approval this field exists to eliminate. A sentinel that omits the
    key (pre-#2102 producer) stamps None — recorded absence, not a wildcard.

    Every PLAN stamp of an adopted row first drops its ``plan_signature``: the
    signature belongs to the approval being replaced. A row holding a returned
    plan is not stamped at all, because only :func:`settle_plan_signature`
    approves such a plan (#4042).

    Returns what THIS call stamped, which is what the caller reports back under
    ``plan_approved_fingerprint``: None on every non-PLAN path, where reading
    the field off the row instead would report whatever some *earlier* plan
    approval left there as though this approval had bound it.
    """
    if from_stage != Stage.PLAN.value:
        return None
    if task.adopted_pr_url is not None:
        task.plan_signature = None
    if awaits_plan_signature(task):
        return None
    task.plan_approved_at = datetime.now(UTC)
    fingerprint = (session.last_result or {}).get(PLAN_DRAFT_FINGERPRINT_KEY)
    if isinstance(fingerprint, str) and not is_plan_draft_fingerprint(fingerprint):
        # #2382: a malformed digest is recorded absence, never a binding. The
        # schema now rejects this shape on every door write, so this only
        # fires for a `last_result` persisted before that validator shipped.
        _log.warning(
            "approve: session %s sentinel plan_draft_fingerprint is not a "
            "64-character lowercase hex digest (got %d characters); "
            "stamping plan_approved_fingerprint=None",
            session.id,
            len(fingerprint),
        )
        fingerprint = None
    task.plan_approved_fingerprint = (
        fingerprint if isinstance(fingerprint, str) else None
    )
    return task.plan_approved_fingerprint


def read_plan_file(path: Path) -> PlanFile | None:
    """A regular, non-symlink UTF-8 plan file under a real ``.cw``, or None."""
    try:
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return None
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return PlanFile(
        text, compute_plan_draft_fingerprint(text), parse_plan_files_modified(text)
    )


def _has_current_signoff(body: str) -> bool:
    """Whether both signoff markers are closed and at their current versions."""
    for marker, version in (
        (_PLAN_SPEC_MARKER, _PLAN_SPEC_MARKER_VERSION),
        (_PLAN_SOUNDNESS_MARKER, _PLAN_SOUNDNESS_MARKER_VERSION),
    ):
        found = _marker_version(body, marker=marker)
        if found is None or found.split()[-1:] != [version]:
            return False
    return True


def _signoff_marked_plan(tree: Path) -> PlanFile | None:
    """``.cw/plan.md`` with current markers and no differing draft beside it."""
    plan = read_plan_file(tree / _PLAN_RELATIVE_PATH)
    if plan is None or not _has_current_signoff(plan.text):
        return None
    draft_path = tree / PLAN_DRAFT_RELATIVE_PATH
    if draft_path.is_symlink() or draft_path.exists():
        draft = read_plan_file(draft_path)
        if draft is None or draft.fingerprint != plan.fingerprint:
            return None
    return plan


def _stations_reviewed(
    task: TicketTask,
    client_cfg: ClientConfig,
    session: Session,
    hold: PlanSignatureHold,
    plan_text: str,
) -> bool:
    """Whether both review stations reviewed *plan_text* in this return episode.

    Signoff markers alone prove nothing on claude-native, where the worker
    writes them: the harness's own subagent records must show both stations.
    On codex cw itself runs both stations and stamps the markers only after both
    are clean (``codex_plan/_exits._complete``), so the current markers are the
    evidence. No other backend runs a station.
    """
    # Deferred: ``cw.executor`` reaches back through the ``cw.dev_queue``
    # package initializer.
    executor = importlib.import_module("cw.executor")
    capabilities = importlib.import_module("cw.executor._capabilities")
    backend = executor.resolve_executor_config(Stage.PLAN, task, client_cfg).backend
    evidence = capabilities.plan_station_evidence(backend)
    if evidence == "harness_records":
        return native_stations_reviewed(session, plan_text, since=hold.applied_at)
    return bool(evidence == "cw_stations")


def returned_plan_review(
    task: TicketTask, client_cfg: ClientConfig | None, session: Session | None
) -> ReturnedPlanReview:
    """Read whether a held row's current plan was reviewed and may be signed.

    Only the plan of a session that started after the hold, in that session's
    own worktree, at the PLAN stage, can qualify.
    """
    approve = dev_queue_command("approve", task)
    unreviewed = ReturnedPlanReview(
        None,
        "no current reviewed .cw/plan.md; nothing to sign yet:"
        f" {approve} re-runs plan review",
    )
    hold = task.plan_hold
    if hold is None or task.stage != Stage.PLAN or client_cfg is None:
        return unreviewed
    tree = park_worktree(task, session)
    if session is None or tree is None or session.started_at < hold.applied_at:
        return unreviewed
    plan = _signoff_marked_plan(tree)
    if plan is None:
        return unreviewed
    if not plan.files:
        return ReturnedPlanReview(
            None,
            "returned plan lists no files; nothing to sign:"
            f" {approve} re-runs planning",
        )
    if not _stations_reviewed(task, client_cfg, session, hold, plan.text):
        return unreviewed
    return ReturnedPlanReview(
        plan.fingerprint,
        f"returned plan reviewed ({plan.fingerprint[:_FINGERPRINT_DISPLAY_LEN]});"
        f" awaiting signature: {approve}",
    )


def park_for_plan_signature(
    task: TicketTask,
    client_cfg: ClientConfig | None,
    session: Session | None,
    *,
    unproductive: bool = True,
    extra_breadcrumbs: str = "",
) -> None:
    """Park a row that holds a returned plan at ``approval_gate``. In place.

    Records the reviewed fingerprint and session when the plan may be signed,
    and clears them otherwise, so a later approval re-runs planning and signs
    nothing. The caller saves the row. *extra_breadcrumbs* follows the review's own
    on the attention event.
    """
    review = returned_plan_review(task, client_cfg, session)
    if hold := task.plan_hold:
        hold.reviewed_fingerprint = review.fingerprint
        hold.reviewed_session_id = (
            task.session_id if review.fingerprint is not None else None
        )
    record_event(
        OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        {
            "session_id": task.session_id or "",
            "session_name": "",
            "client": task.client,
            "ticket_id": task.ticket_id,
            "claude_session_id": None,
            "paused_status": APPROVAL_GATE_REASON,
            "breadcrumbs": "; ".join(
                filter(None, (review.breadcrumbs, extra_breadcrumbs))
            ),
            "crashed": False,
            "lane": task.lane,
        },
        correlation_id=task.ticket_id,
    )
    transition_task_status(
        task,
        QueueItemStatus.BLOCKED_ON_USER,
        disposition=APPROVAL_GATE_REASON,
        unproductive=unproductive,
    )


def installed_scope_policy(tree: Path) -> str | None:
    """The installed scope gate's policy hash, or None when it is unavailable."""
    # Deferred: the stage-verification gates import the codex fix-loop modules,
    # which reach back into ``cw.dev_queue``.
    impl_gates = importlib.import_module("cw.stage_verification.impl_gates")
    policy: str | None = impl_gates.scope_policy_fingerprint(tree)
    return policy


def _signature(
    client_cfg: ClientConfig,
    tree: Path,
    plan: PlanFile,
    *,
    mechanism: PlanSignatureMechanism,
    actor: str,
    human_required: bool,
    signed_at: datetime,
) -> PlanSignature:
    return PlanSignature(
        plan_fingerprint=plan.fingerprint,
        files=plan.files,
        worktree=str(tree),
        review_policy=review_policy_fingerprint(client_cfg.review),
        scope_policy=installed_scope_policy(tree),
        mechanism=mechanism,
        actor=actor,
        human_required=human_required,
        signed_at=signed_at,
    )


def _sign_returned_plan(
    task: TicketTask,
    client_cfg: ClientConfig,
    session: Session,
    hold: PlanSignatureHold,
    *,
    operator_initiated: bool,
    signer: str | None,
) -> str:
    """Record the operator's signature of a held row's reviewed plan. In place."""
    refusal = f"Cannot approve ticket '{task.ticket_id}':"
    if not operator_initiated:
        msg = f"{refusal} a returned plan can only be signed by the operator."
        raise ApproveGateError(msg)
    if not signer:
        msg = (
            f"{refusal} the signer identity could not be resolved; nothing was signed."
        )
        raise ApproveGateError(msg)
    tree = park_worktree(task, session)
    plan = None if tree is None else _signoff_marked_plan(tree)
    if (
        tree is None
        or plan is None
        or not plan.files
        or hold.reviewed_session_id != task.session_id
        or hold.reviewed_fingerprint != plan.fingerprint
    ):
        msg = f"{refusal} no reviewed returned plan to sign."
        raise ApproveGateError(msg)
    now = datetime.now(UTC)
    signature = _signature(
        client_cfg,
        tree,
        plan,
        mechanism="operator",
        actor=signer,
        human_required=True,
        signed_at=now,
    )
    hold.signed_at = now
    hold.signed_fingerprint = plan.fingerprint
    hold.signed_by = signer
    task.plan_approved_at = now
    task.plan_approved_fingerprint = plan.fingerprint
    task.plan_signature = signature
    return plan.fingerprint


def _record_ordinary_signature(
    task: TicketTask,
    client_cfg: ClientConfig,
    session: Session,
    *,
    operator_initiated: bool,
    signer: str | None,
) -> None:
    """Record an unheld adopted row's approval as a signature, when provable.

    The stamped fingerprint must match a plan file in the park worktree that
    lists files. Nothing is recorded otherwise, and nothing is refused: a null
    fingerprint is absent evidence. Where a human is required, only an operator
    with a resolved identity signs.
    """
    fingerprint = task.plan_approved_fingerprint
    human_required = is_human_kept_gate(task)
    if human_required and not (operator_initiated and signer):
        return
    tree = park_worktree(task, session)
    if fingerprint is None or tree is None:
        return
    candidates = (
        read_plan_file(tree / relative)
        for relative in (PLAN_DRAFT_RELATIVE_PATH, _PLAN_RELATIVE_PATH)
    )
    plan = next(
        (c for c in candidates if c and c.fingerprint == fingerprint and c.files), None
    )
    if plan is None:
        return
    task.plan_signature = _signature(
        client_cfg,
        tree,
        plan,
        mechanism="operator" if operator_initiated else "recipe",
        actor=signer or "",
        human_required=human_required,
        signed_at=datetime.now(UTC),
    )


def settle_plan_signature(
    task: TicketTask,
    client_cfg: ClientConfig,
    session: Session,
    *,
    operator_initiated: bool,
    signer: str | None,
) -> str | None:
    """Settle the plan signature of an approval that is about to advance a row.

    A row holding a returned plan is signed here or the approval is refused.
    Any other adopted row at PLAN gets a signature only when the evidence is in
    hand. Returns the fingerprint a held row's signature bound, else None.

    Raises:
        ApproveGateError: a held row, and the caller is not the operator, has no
            signer, or has no reviewed returned plan. Nothing is mutated.
    """
    if task.stage != Stage.PLAN:
        return None
    hold = task.plan_hold
    if hold is not None and awaits_plan_signature(task):
        return _sign_returned_plan(
            task,
            client_cfg,
            session,
            hold,
            operator_initiated=operator_initiated,
            signer=signer,
        )
    if task.adopted_pr_url is not None:
        _record_ordinary_signature(
            task,
            client_cfg,
            session,
            operator_initiated=operator_initiated,
            signer=signer,
        )
    return None


def resolve_plan_signer(ticket_id: str, client_name: str) -> str | None:
    """The operator login that would sign *ticket_id*'s approval, or None.

    Read before the queue lock, and only for an adopted row at PLAN: resolving
    a login may run ``gh``. A ticket with no row resolves None, so the approval
    itself reports it.
    """
    try:
        task = _find_ticket(load_dev_queue(), ticket_id, client_name)
    except CwError:
        return None
    if task.adopted_pr_url is None or task.stage != Stage.PLAN:
        return None
    return resolve_operator_login(get_client(client_name))
