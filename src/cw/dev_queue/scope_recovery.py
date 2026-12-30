"""Recovery of an adopted row parked ``plan_scope_drift``, with zero grants (#4042).

Two actions on one park. ``replan`` returns the row to PLAN, moves the old
authority and review feedback onto a receipt, archives the stale ``.cw/``
files and holds the row until the operator signs a reviewed new plan.
``retry-original-plan`` re-runs IMPL on the unchanged signed plan, only once
the blocker recorded against this park merged and
:func:`cw.dev_queue.scope_obsolescence.demonstrate_obsolete_blocker` proves it
cleared the park. Neither action grants a file.

This module owns replay, the two locked transitions and the blocker binding;
:mod:`cw.dev_queue.scope_recovery_snapshot` owns eligibility and the token. The
proof runs before the queue lock; the locked body rereads everything it decides
on.
"""

from __future__ import annotations

import importlib
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, Literal, NamedTuple
from uuid import uuid4

from cw.dev_queue.crud import _find_ticket
from cw.dev_queue.lifecycle import _reset_for_same_stage_requeue, _stage_regress
from cw.dev_queue.merge_prerequisites import (
    PrerequisiteResult,
    bind_scope_blocker,
    scope_blocker_bound,
)
from cw.dev_queue.requeue.live_session import _refuse_if_live_session
from cw.dev_queue.scope_drift import drop_stale_review_feedback
from cw.dev_queue.scope_drift_guard import (
    PARK_CHANGED,
    ScopeGrantNotAppliedError,
    check_adopted_pr_head,
    is_scope_drift_park,
)
from cw.dev_queue.scope_obsolescence import demonstrate_obsolete_blocker
from cw.dev_queue.scope_recovery_snapshot import (
    REPLAN,
    RETRY,
    recovery_snapshot,
    signed_plan,
)
from cw.dev_queue.scope_recovery_state import (
    AppliedReceipt,
    ScopeRecoveryNotAppliedError,
    archive_manifest,
    find_applied_receipt,
    finish_scope_archive,
    park_episode,
    stale_receipt_reason,
)
from cw.dev_queue.storage import _lock, load_dev_queue, save_dev_queue
from cw.events import read_events, record_event
from cw.exceptions import (
    CwError,
    RequeueLiveSessionError,
    RequeueRosterUnreadableError,
)
from cw.gh import branch_head_sha_on_origin
from cw.merge_probe import PROBE_TIMEOUT_SECONDS, GitFailedError, git_bounded
from cw.models import OrchestratorEventType, Stage, resolve_base_branch
from cw.models.merge_prerequisite import unsatisfied
from cw.models.scope_recovery import (
    PlanSignatureHold,
    ReplacedAuthority,
    ScopeBlockerBinding,
    ScopeRecoveryReceipt,
)
from cw.worktree import _git_dir

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from cw.dev_queue.scope_obsolescence import ScopeMeter
    from cw.dev_queue.scope_recovery_snapshot import (
        BoundBlocker,
        OwnedPark,
        RecoverySnapshot,
    )
    from cw.dev_queue.scope_recovery_state import (
        ArchiveOutcome,
        RecoveryFacts,
        RecoveryFactsReader,
    )
    from cw.models import DevQueueStore, QueueItemStatus, TicketTask
    from cw.models.pr_ref import PrRef
    from cw.models.scope_recovery import ScopeRecoveryAction, ScopeRetryProof
    from cw.native_daemon import NativeDaemonClient

_log = logging.getLogger(__name__)

_EVENT_REASON: Final = "cli_recover_plan_scope_drift"
_HEAD_UNAVAILABLE: Final = "head_unavailable"
_BASE_MOVED: Final = "base_moved"
_WORKTREE_MISMATCH: Final = "worktree_mismatch"


class RecoveryRequest(NamedTuple):
    """The action asked for and the head and park it is pinned to."""

    action: ScopeRecoveryAction
    expected_head: str
    expected_park: str


class RowPosition(NamedTuple):
    """Where the row a command acts on is now."""

    status: QueueItemStatus
    stage: Stage
    blocked_reason: str | None


class RecoveryResult(NamedTuple):
    """What one recovery call did.

    ``changed`` is True when this call applied the transition or completed its
    archive. ``archive`` is set only while a replan's archive stays incomplete,
    and ``held_prerequisite`` names a PR still holding a replanned row.
    """

    outcome: Literal["applied", "already_applied", "stale"]
    changed: bool
    event_recorded: bool
    receipt: ScopeRecoveryReceipt
    current: RowPosition
    stale_reason: str | None = None
    archive: ArchiveOutcome | None = None
    held_prerequisite: int | None = None


class ReplayLookup(NamedTuple):
    """The receipt a token already applied, judged against the current rows."""

    applied: AppliedReceipt
    selected: TicketTask
    stale_reason: str | None

    @property
    def needs_write(self) -> bool:
        """Whether a replay still has an archive to finish or an event to record."""
        receipt = self.applied.receipt
        return self.stale_reason is None and (
            receipt.event_recorded_at is None
            or (receipt.action == REPLAN and receipt.state == "pending")
        )


class _Cleared(NamedTuple):
    """A request that passed every locked check; ``retry`` is set for a retry."""

    owned: OwnedPark
    park_extra_files: list[str] | None
    retry: tuple[BoundBlocker, ScopeRetryProof] | None


# -- replay ----------------------------------------------------------------------


def _position(task: TicketTask) -> RowPosition:
    return RowPosition(task.status, task.stage, task.blocked_reason)


def _find_replay(
    store: DevQueueStore, ticket_id: str, client_name: str, request: RecoveryRequest
) -> ReplayLookup | None:
    applied = find_applied_receipt(store, ticket_id, client_name, request.expected_park)
    if applied is None:
        return None
    selected = _find_ticket(store, ticket_id, client_name, warn=False)
    reason = stale_receipt_reason(
        applied,
        selected,
        action=request.action,
        expected_head=request.expected_head,
    )
    return ReplayLookup(applied, selected, reason)


def lookup_replay(
    ticket_id: str, client_name: str, request: RecoveryRequest
) -> ReplayLookup | None:
    """Lockless: the receipt the request's token already applied, if any.

    A caller uses ``needs_write`` to decide whether the replay will write.
    """
    return _find_replay(load_dev_queue(), ticket_id, client_name, request)


def _event_payload(receipt: ScopeRecoveryReceipt) -> dict[str, object]:
    payload: dict[str, object] = {
        "ticket_id": receipt.ticket_id,
        "client": receipt.client,
        "from_stage": receipt.from_stage.value,
        "to_stage": receipt.to_stage.value,
        "reason": _EVENT_REASON,
        "regressed": receipt.action == REPLAN,
        "action": receipt.action,
        "transition_id": receipt.transition_id,
        "head_sha": receipt.head_sha,
        "pr_url": receipt.pr_url,
        "park_token": receipt.park_token,
        "actor": receipt.actor,
        "applied_at": receipt.applied_at.isoformat(),
        "granted_files": [],
    }
    proof = receipt.proof
    if proof is None:
        payload["archive_state"] = receipt.state
        payload["archived"] = [entry.name for entry in receipt.archived or []]
        return payload
    payload.update(
        proof.model_dump(
            include={
                "base_branch",
                "bound_base_oid",
                "proof_base_oid",
                "blocker_repo",
                "blocker_pr",
                "merge_commit",
            }
        )
    )
    return payload


def _recorded_event_at(receipt: ScopeRecoveryReceipt) -> datetime | None:
    """When the inbox already holds this transition's event, else None."""
    return next(
        (
            event.created_at
            for event in read_events(
                event_types=[OrchestratorEventType.TICKET_REQUEUED]
            )
            if event.payload.get("transition_id") == receipt.transition_id
        ),
        None,
    )


def _record_recovery_event(
    store: DevQueueStore, receipt: ScopeRecoveryReceipt, *, replay: bool
) -> bool:
    """Record the transition's event once; report whether the inbox holds it.

    A replay searches the inbox first, so a crash on either side of the event
    yields one event. An event failure never undoes the transition.
    """
    if receipt.event_recorded_at is not None:
        return True
    try:
        recorded_at = _recorded_event_at(receipt) if replay else None
        if recorded_at is None:
            recorded_at = record_event(
                OrchestratorEventType.TICKET_REQUEUED,
                _event_payload(receipt),
                correlation_id=receipt.ticket_id,
            ).created_at
    except (CwError, OSError, ValueError) as exc:
        _log.warning(
            "scope recovery event not recorded: ticket=%s client=%s transition=%s: %s",
            receipt.ticket_id,
            receipt.client,
            receipt.transition_id,
            exc,
        )
        return False
    receipt.event_recorded_at = recorded_at
    save_dev_queue(store)
    return True


def _finish_archive(
    store: DevQueueStore, task: TicketTask, receipt: ScopeRecoveryReceipt
) -> tuple[bool, ArchiveOutcome | None]:
    """Finish a pending replan archive; ``(completed now, what is left)``."""
    if receipt.action != REPLAN or receipt.state != "pending":
        return False, None
    outcome = finish_scope_archive(task, receipt)
    if not outcome.complete:
        return False, outcome
    save_dev_queue(store)
    return True, None


def _replay(store: DevQueueStore, lookup: ReplayLookup) -> RecoveryResult:
    """Answer a token that already applied. Writes only if ``needs_write``."""
    task, receipt = lookup.applied
    if lookup.stale_reason is not None:
        return RecoveryResult(
            outcome="stale",
            changed=False,
            event_recorded=receipt.event_recorded_at is not None,
            receipt=receipt,
            current=_position(lookup.selected),
            stale_reason=lookup.stale_reason,
        )
    changed, archive, recorded = False, None, True
    if lookup.needs_write:
        changed, archive = _finish_archive(store, task, receipt)
        recorded = _record_recovery_event(store, receipt, replay=True)
    return RecoveryResult(
        outcome="already_applied",
        changed=changed,
        event_recorded=recorded,
        receipt=receipt,
        current=_position(task),
        archive=archive,
    )


def _replay_if_applied(
    ticket_id: str, client_name: str, request: RecoveryRequest, *, bounded: bool
) -> RecoveryResult | None:
    """Replay lock-free when nothing is left to write, else under the lock."""
    store = load_dev_queue()
    lookup = _find_replay(store, ticket_id, client_name, request)
    if lookup is None:
        return None
    if not lookup.needs_write:
        return _replay(store, lookup)
    with _lock(bounded=bounded):
        store = load_dev_queue()
        lookup = _find_replay(store, ticket_id, client_name, request)
        return None if lookup is None else _replay(store, lookup)


# -- applying ------------------------------------------------------------------


def _refusal(
    reason: str, snapshot: RecoverySnapshot, action: ScopeRecoveryAction
) -> ScopeRecoveryNotAppliedError:
    """A refusal that says whether a refused retry leaves replan open."""
    return ScopeRecoveryNotAppliedError(
        reason,
        replan_available=action == RETRY and snapshot.refusal(REPLAN) is None,
    )


def _locked_row(store: DevQueueStore, ticket_id: str, client_name: str) -> TicketTask:
    try:
        return _find_ticket(store, ticket_id, client_name, warn=False)
    except CwError as exc:
        raise ScopeRecoveryNotAppliedError(PARK_CHANGED) from exc


def _live_base(task: TicketTask, expected_head: str, repo: str | None) -> str:
    """The open adopted PR's base branch, once its live head is *expected_head*."""
    try:
        _head, base = check_adopted_pr_head(task, expected_head, repo)
    except ScopeGrantNotAppliedError as exc:
        raise ScopeRecoveryNotAppliedError(exc.reason) from exc
    return base


def _refuse_live_session(
    ticket_id: str, client_name: str, native_daemon: NativeDaemonClient
) -> None:
    try:
        _refuse_if_live_session(ticket_id, client_name, native_daemon=native_daemon)
    except RequeueRosterUnreadableError as exc:
        reason = "roster_unreadable"
        raise ScopeRecoveryNotAppliedError(reason) from exc
    except RequeueLiveSessionError as exc:
        reason = "live_session"
        raise ScopeRecoveryNotAppliedError(reason, session_ids=exc.session_ids) from exc


def _fetch_adopted(facts: RecoveryFacts, task: TicketTask) -> None:
    """Fetch the adopted branch and its base so the proof can read them."""
    if facts.client is None or task.branch is None:
        return
    # Deferred: cw.dispatch imports cw.dev_queue at module level.
    gate = importlib.import_module("cw.dispatch.adopted_head_gate")
    for branch in (task.branch, resolve_base_branch(facts.client, task)):
        gate.fetch_adopted_branch(facts.client, branch)


def _prepare(
    ticket_id: str,
    client_name: str,
    request: RecoveryRequest,
    *,
    read_facts: RecoveryFactsReader,
    repo: str | None,
    native_daemon: NativeDaemonClient,
    meter: ScopeMeter,
) -> ScopeRetryProof | None:
    """The lock-free work: fetch, the live-session refusal and the retry proof.

    The proof is read only for the park the request names; the locked checks
    refuse every other request.
    """
    store = load_dev_queue()
    try:
        task = _find_ticket(store, ticket_id, client_name, warn=False)
    except CwError:
        task = None
    facts = None
    if task is not None and request.action == RETRY:
        facts = read_facts(task)
        _fetch_adopted(facts, task)
    _refuse_live_session(ticket_id, client_name, native_daemon)
    if task is None or facts is None:
        return None
    snapshot = recovery_snapshot(task, facts, store.tasks)
    owned = snapshot.owned
    if (
        owned is None
        or repo is None
        or snapshot.token != request.expected_park
        or owned.head_sha != request.expected_head
        or snapshot.refusal(RETRY) is not None
    ):
        return None
    try:
        return demonstrate_obsolete_blocker(
            task,
            snapshot,
            repo_dir=_git_dir(owned.client),
            repo=repo,
            meter=meter,
        )
    except ScopeRecoveryNotAppliedError as exc:
        raise _refusal(exc.reason, snapshot, RETRY) from exc


def _worktree_refusal(owned: OwnedPark, action: ScopeRecoveryAction) -> str | None:
    """The worktree must be on the branch, and a retry's HEAD on the pin.

    A replan skips an absent worktree: there is nothing to archive.
    """
    if action == REPLAN and not owned.worktree.is_dir():
        return None
    try:
        branch = git_bounded(
            owned.worktree,
            ["symbolic-ref", "--quiet", "--short", "HEAD"],
            PROBE_TIMEOUT_SECONDS,
        )
        if branch.returncode != 0 or branch.stdout.strip() != owned.branch:
            return _WORKTREE_MISMATCH
        if action == REPLAN:
            return None
        head = git_bounded(owned.worktree, ["rev-parse", "HEAD"], PROBE_TIMEOUT_SECONDS)
    except GitFailedError:
        return _HEAD_UNAVAILABLE
    return None if head.stdout.strip() == owned.head_sha else "stale_head"


def _proof_base_refusal(
    owned: OwnedPark, base_branch: str, proof: ScopeRetryProof
) -> str | None:
    """The origin base must still be the tip the proof measured."""
    sha, _gh_available = branch_head_sha_on_origin(
        base_branch, cwd=_git_dir(owned.client)
    )
    if sha is None:
        return "blocker_unverified"
    return None if sha == proof.proof_base_oid else _BASE_MOVED


def _check_locked(
    task: TicketTask,
    rows: Sequence[TicketTask],
    request: RecoveryRequest,
    *,
    read_facts: RecoveryFactsReader,
    repo: str | None,
    proof: ScopeRetryProof | None,
) -> _Cleared:
    """Every check of the locked transition. Raises; never mutates."""
    action = request.action
    if not is_scope_drift_park(task):
        raise ScopeRecoveryNotAppliedError(PARK_CHANGED)
    live_base = _live_base(task, request.expected_head, repo)
    snapshot = recovery_snapshot(task, read_facts(task), rows)
    owned = snapshot.owned
    if owned is None:
        raise ScopeRecoveryNotAppliedError(snapshot.base_refusal or PARK_CHANGED)
    if snapshot.token != request.expected_park:
        raise ScopeRecoveryNotAppliedError(PARK_CHANGED)
    refusal = snapshot.refusal(action)
    if refusal is None and live_base != snapshot.base_branch:
        refusal = _BASE_MOVED
    refusal = refusal or _worktree_refusal(owned, action)
    if refusal is not None:
        raise _refusal(refusal, snapshot, action)
    if action == REPLAN:
        return _Cleared(owned, snapshot.park_extra_files, None)
    # No proof means the park became eligible only after the lock-free read.
    if proof is None or snapshot.bound is None:
        raise ScopeRecoveryNotAppliedError(PARK_CHANGED)
    refusal = _proof_base_refusal(owned, snapshot.base_branch, proof)
    if refusal is not None:
        raise _refusal(refusal, snapshot, action)
    return _Cleared(owned, snapshot.park_extra_files, (snapshot.bound, proof))


def _new_receipt(
    task: TicketTask, cleared: _Cleared, request: RecoveryRequest, actor: str
) -> ScopeRecoveryReceipt:
    owned = cleared.owned
    return ScopeRecoveryReceipt(
        transition_id=uuid4().hex,
        action=request.action,
        client=task.client,
        ticket_id=task.ticket_id,
        row_created_at=task.created_at,
        state="pending",
        park_token=request.expected_park,
        parked_at=owned.parked_at,
        session_id=owned.session_id,
        blocker_digest=owned.digest,
        head_sha=owned.head_sha,
        pr_url=owned.pr_url,
        worktree=str(owned.worktree),
        actor=actor,
        applied_at=datetime.now(UTC),
        from_stage=task.stage,
        to_stage=Stage.PLAN if request.action == REPLAN else Stage.IMPL,
        park_extra_files=cleared.park_extra_files,
    )


def _clear_grant_transport(task: TicketTask) -> None:
    task.scope_drift_approved_extra_files = None
    task.scope_drift_approved_head = None


def _apply_replan(
    task: TicketTask, worktree: Path, receipt: ScopeRecoveryReceipt
) -> None:
    """Return the row to PLAN under a new signature hold. In place.

    The receipt retains what the regress clears. No regress attempt is charged.
    """
    receipt.replaced = ReplacedAuthority(
        plan_approved_at=task.plan_approved_at,
        plan_approved_fingerprint=task.plan_approved_fingerprint,
        plan_signature=task.plan_signature,
        scope_grants=list(task.scope_grants),
        review_feedback=task.review_feedback,
    )
    receipt.archived = archive_manifest(worktree)
    _stage_regress(task, Stage.PLAN, count_attempt=False)
    task.must_fix_override = None
    _clear_grant_transport(task)
    task.plan_hold = PlanSignatureHold(
        transition_id=receipt.transition_id, applied_at=receipt.applied_at
    )
    task.scope_recoveries.append(receipt)


def _apply_retry(
    task: TicketTask,
    bound: BoundBlocker,
    proof: ScopeRetryProof,
    receipt: ScopeRecoveryReceipt,
) -> None:
    """Re-queue IMPL on the unchanged signed plan. In place."""
    receipt.proof = proof
    if bound.entry.satisfied_at is None:
        bound.entry.satisfied_at = receipt.applied_at
    drop_stale_review_feedback(task, receipt.head_sha)
    _reset_for_same_stage_requeue(task)
    task.regressed_into_stage = None
    _clear_grant_transport(task)
    task.scope_recoveries.append(receipt)


def _held_prerequisite(task: TicketTask, action: ScopeRecoveryAction) -> int | None:
    """The PR still holding a replanned row, if any."""
    if action != REPLAN:
        return None
    return next((e.pr.number for e in unsatisfied(task.merge_prerequisites)), None)


def _apply_locked(
    ticket_id: str,
    client_name: str,
    request: RecoveryRequest,
    *,
    read_facts: RecoveryFactsReader,
    repo: str | None,
    actor: str,
    proof: ScopeRetryProof | None,
) -> RecoveryResult:
    """The locked body of :func:`recover_plan_scope_drift`.

    The first save holds row, hold and receipt together; the archive and the
    event follow, and a replay finishes whatever a crash left of them.
    """
    store = load_dev_queue()
    lookup = _find_replay(store, ticket_id, client_name, request)
    if lookup is not None:
        return _replay(store, lookup)
    task = _locked_row(store, ticket_id, client_name)
    cleared = _check_locked(
        task, store.tasks, request, read_facts=read_facts, repo=repo, proof=proof
    )
    receipt = _new_receipt(task, cleared, request, actor)
    if cleared.retry is None:
        _apply_replan(task, cleared.owned.worktree, receipt)
    else:
        _apply_retry(task, *cleared.retry, receipt)
    save_dev_queue(store)
    _completed, archive = _finish_archive(store, task, receipt)
    recorded = _record_recovery_event(store, receipt, replay=False)
    return RecoveryResult(
        outcome="applied",
        changed=True,
        event_recorded=recorded,
        receipt=receipt,
        current=_position(task),
        archive=archive,
        held_prerequisite=_held_prerequisite(task, request.action),
    )


def recover_plan_scope_drift(
    ticket_id: str,
    client_name: str,
    request: RecoveryRequest,
    *,
    read_facts: RecoveryFactsReader,
    repo: str | None,
    actor: str,
    native_daemon: NativeDaemonClient,
    meter: ScopeMeter,
    bounded: bool = False,
) -> RecoveryResult:
    """Apply, replay or refuse one recovery of an adopted scope drift park.

    A token that already applied returns ``already_applied`` or ``stale``
    without reading config, the daemon, gh or git. *repo* is the client's
    ``owner/repo`` slug and *actor* the audited login, ``""`` if unresolved.

    Raises:
        ScopeRecoveryNotAppliedError: refused; the queue and ``.cw/`` are
            unchanged.
    """
    replayed = _replay_if_applied(ticket_id, client_name, request, bounded=bounded)
    if replayed is not None:
        return replayed
    try:
        proof = _prepare(
            ticket_id,
            client_name,
            request,
            read_facts=read_facts,
            repo=repo,
            native_daemon=native_daemon,
            meter=meter,
        )
    except ScopeRecoveryNotAppliedError:
        # A concurrent call may have applied this park while we were reading.
        replayed = _replay_if_applied(ticket_id, client_name, request, bounded=bounded)
        if replayed is None:
            raise
        return replayed
    with _lock(bounded=bounded):
        return _apply_locked(
            ticket_id,
            client_name,
            request,
            read_facts=read_facts,
            repo=repo,
            actor=actor,
            proof=proof,
        )


# -- binding an external blocker -------------------------------------------------


def _check_sole_blocker(task: TicketTask, ref: PrRef, owned: OwnedPark) -> None:
    """No other open prerequisite, and no other PR bound to this park."""
    key = ref.key()
    others = [e for e in task.merge_prerequisites if e.pr.key() != key]
    if task.blocked_on_pr is not None or unsatisfied(others):
        reason = "external_blocker_open"
        raise ScopeRecoveryNotAppliedError(reason)
    if any(
        (binding.session_id, binding.parked_at) == (owned.session_id, owned.parked_at)
        for entry in others
        for binding in entry.scope_blockers
    ):
        reason = "blocker_not_sole"
        raise ScopeRecoveryNotAppliedError(reason)


def _new_binding(
    task: TicketTask,
    ref: PrRef,
    facts: RecoveryFacts,
    snapshot: RecoverySnapshot,
    *,
    park: str,
    repo: str,
    bound_base_oid: str,
    actor: str,
) -> ScopeBlockerBinding:
    """The binding of *ref* to the park named by *park*, or a refusal."""
    if snapshot.token != park:
        raise ScopeRecoveryNotAppliedError(PARK_CHANGED)
    owned = snapshot.owned
    if owned is None:
        raise ScopeRecoveryNotAppliedError(snapshot.base_refusal or PARK_CHANGED)
    if facts.session_archived:
        reason = "session_pruned"
        raise ScopeRecoveryNotAppliedError(reason)
    signature = signed_plan(task, owned, snapshot.plan_text)
    if isinstance(signature, str):
        raise ScopeRecoveryNotAppliedError(signature)
    if _live_base(task, owned.head_sha, repo) != snapshot.base_branch:
        raise ScopeRecoveryNotAppliedError(_BASE_MOVED)
    paths = snapshot.park_extra_files
    if paths is None:
        reason = "park_paths_unreadable"
        raise ScopeRecoveryNotAppliedError(reason)
    _check_sole_blocker(task, ref, owned)
    return ScopeBlockerBinding(
        session_id=owned.session_id,
        parked_at=owned.parked_at,
        blocker_digest=owned.digest,
        head_sha=owned.head_sha,
        base_branch=snapshot.base_branch,
        bound_base_oid=bound_base_oid,
        plan_fingerprint=signature.plan_fingerprint,
        fence=list(signature.files),
        park_extra_files=paths,
        actor=actor,
        bound_at=datetime.now(UTC),
    )


def _already_bound(task: TicketTask, ref: PrRef) -> bool:
    session_id = park_episode(task).session_id
    return is_scope_drift_park(task) and scope_blocker_bound(
        task,
        ref,
        session_id=session_id,
        parked_at=task.completed_at,
        head_sha=task.adopted_head_sha,
    )


def record_scope_blocker(
    ticket_id: str,
    client_name: str,
    ref: PrRef,
    *,
    park: str,
    read_facts: RecoveryFactsReader,
    repo: str,
    bound_base_oid: str,
    actor: str,
    bounded: bool = False,
) -> PrerequisiteResult:
    """Record open PR *ref* as the sole external blocker of the current park.

    The caller verified *ref* is OPEN in *repo* and read *bound_base_oid*, the
    base tip now. A park already bound to *ref* is ``unchanged``. Adds the
    merge prerequisite or annotates the existing one; records no event.

    Raises:
        ScopeRecoveryNotAppliedError: refused; nothing changed.
        CwError: the prerequisite itself cannot be declared.
    """
    with _lock(bounded=bounded):
        store = load_dev_queue()
        task = _locked_row(store, ticket_id, client_name)
        if _already_bound(task, ref):
            return PrerequisiteResult(
                ticket_id=task.ticket_id,
                client=task.client,
                pr_number=ref.number,
                outcome="unchanged",
                released=False,
                restamped_to=None,
            )
        facts = read_facts(task)
        binding = _new_binding(
            task,
            ref,
            facts,
            recovery_snapshot(task, facts, store.tasks),
            park=park,
            repo=repo,
            bound_base_oid=bound_base_oid,
            actor=actor,
        )
        return bind_scope_blocker(store, task, ref, repo=repo, binding=binding)
