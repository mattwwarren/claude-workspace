"""Eligibility and token of a plan scope drift recovery (#4042).

:func:`recovery_snapshot` is the one reading of a park, shared by the view, the
blocker binding and the locked transition: the park token, and why each of the
two recovery actions is open or refused. It reads files only: no subprocess, no
write and no network, so it is safe under the queue lock and in a lockless view.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Final, NamedTuple

from cw.dev_queue.next_commands import is_human_kept_gate
from cw.dev_queue.plan_signing import (
    installed_scope_policy,
    plan_return_refusal,
    read_plan_file,
)
from cw.dev_queue.scope_drift_guard import (
    PARK_CHANGED,
    exact_scope_paths,
    is_scope_drift_park,
    park_blocker,
    park_worktree,
)
from cw.dev_queue.scope_recovery_state import (
    CW_DIRECTORY,
    PLAN_ARTIFACT_NAMES,
    PLAN_FILE_NAME,
    episode_owner_matches,
    file_digest,
    park_episode,
    session_blocker_digest,
)
from cw.models import TERMINAL_SESSION_STATUSES, Stage, resolve_base_branch
from cw.models.merge_prerequisite import unsatisfied
from cw.models.scope_recovery import RETRY_IMPL_BACKENDS
from cw.plan_files import parse_plan_files_modified
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.review_engine.constants import CAUSE_BACKEND_UNSUPPORTED
from cw.scope_grants import review_policy_fingerprint
from cw.worktree import worktree_path_for

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from cw.dev_queue.scope_recovery_state import ParkEpisode, RecoveryFacts
    from cw.models import ClientConfig, Session, TicketTask
    from cw.models.merge_prerequisite import MergePrerequisite
    from cw.models.scope_recovery import (
        PlanSignature,
        ScopeBlockerBinding,
        ScopeRecoveryAction,
    )

REPLAN: Final = "replan"
RETRY: Final = "retry-original-plan"
_DIGEST_VERSION: Final = "scope-recovery-v1"
_PARK_PREFIX: Final = "recovery-"
_UNREADABLE_ARTIFACT: Final = "unreadable"
_WORKTREE_MISMATCH: Final = "worktree_mismatch"


class OwnedPark(NamedTuple):
    """A park that passed every base check, with its proven facts."""

    client: ClientConfig
    session: Session
    session_id: str
    parked_at: datetime
    digest: str
    worktree: Path
    head_sha: str
    branch: str
    pr_url: str


class BoundBlocker(NamedTuple):
    """A prerequisite and its binding to the current park."""

    entry: MergePrerequisite
    binding: ScopeBlockerBinding


class RecoverySnapshot(NamedTuple):
    """One reading of a park: its token, and why each action is or is not open.

    ``owned`` is set when every base check passed. ``park_extra_files`` is None
    when the park's paths cannot be read. ``bound`` is set when a retry is open.
    """

    token: str
    refusals: dict[ScopeRecoveryAction, str | None]
    base_refusal: str | None
    owned: OwnedPark | None
    park_extra_files: list[str] | None
    base_branch: str
    plan_text: str | None
    bound: BoundBlocker | None

    def refusal(self, action: ScopeRecoveryAction) -> str | None:
        """Why *action* is refused, or None when it is open."""
        return self.refusals[action]


def _iso(stamp: datetime | None) -> str | None:
    return None if stamp is None else stamp.isoformat()


def _artifact_state(tree: Path | None, name: str) -> str | None:
    """The raw hash of one plan file; None when absent."""
    if tree is None:
        return None
    path = tree / CW_DIRECTORY / name
    if path.parent.is_symlink():
        return _UNREADABLE_ARTIFACT
    if not os.path.lexists(path):
        return None
    return file_digest(path) or _UNREADABLE_ARTIFACT


def _recovery_token(
    task: TicketTask,
    facts: RecoveryFacts,
    tree: Path | None,
    episode: ParkEpisode,
    digest: str | None,
    base_branch: str,
) -> str:
    """A digest of everything cw observed about the park; confers no authority."""
    session = facts.session
    signature, blocked_on = task.plan_signature, task.blocked_on_pr
    payload = [
        _DIGEST_VERSION,
        task.client,
        task.ticket_id,
        _iso(task.created_at),
        task.adopted_pr_url,
        task.adopted_head_sha,
        task.branch,
        base_branch,
        task.stage.value,
        task.status.value,
        task.blocked_reason,
        _iso(task.completed_at),
        episode.session_id,
        None if session is None else _iso(session.started_at),
        None if session is None else str(session.worktree_path),
        digest,
        [_artifact_state(tree, name) for name in PLAN_ARTIFACT_NAMES],
        None if signature is None else signature.model_dump(mode="json"),
        [
            [entry.pr.key(), binding.model_dump(mode="json")]
            for entry in task.merge_prerequisites
            for binding in entry.scope_blockers
        ],
        [entry.pr.key() for entry in unsatisfied(task.merge_prerequisites)],
        None if blocked_on is None else blocked_on.model_dump(mode="json"),
    ]
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return _PARK_PREFIX + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _park_refusal(task: TicketTask, facts: RecoveryFacts) -> str | None:
    """Base checks 1 to 3: an adopted, ungated scope drift park."""
    if facts.client is None or task.adopted_pr_url is None:
        return PARK_CHANGED
    if is_human_kept_gate(task):
        return "human_gate"
    if (
        not is_scope_drift_park(task)
        or task.adopted_head_sha is None
        or task.branch is None
        or task.completed_at is None
        or task.pr_url != task.adopted_pr_url
    ):
        return PARK_CHANGED
    return None


def _owned_park(
    task: TicketTask,
    facts: RecoveryFacts,
    rows: Sequence[TicketTask],
    tree: Path | None,
    digest: str | None,
) -> OwnedPark | None:
    """Base check 4: this row alone owns the park its session recorded."""
    session, client = facts.session, facts.client
    episode = park_episode(task)
    head, branch, pr_url = task.adopted_head_sha, task.branch, task.adopted_pr_url
    if (
        session is None
        or client is None
        or tree is None
        or digest is None
        or head is None
        or branch is None
        or pr_url is None
        or episode.session_id != session.id
        or episode.parked_at is None
        or episode.owned_until is None
        or not episode_owner_matches(
            task, rows, session, parked_at=episode.owned_until, digest=digest
        )
    ):
        return None
    return OwnedPark(
        client=client,
        session=session,
        session_id=session.id,
        parked_at=episode.parked_at,
        digest=digest,
        worktree=tree,
        head_sha=head,
        branch=branch,
        pr_url=pr_url,
    )


def _held_refusal(task: TicketTask, session: Session) -> str | None:
    """Base check 5: nothing is still working on the row."""
    if session.status not in TERMINAL_SESSION_STATUSES:
        return "session_not_terminal"
    in_flight = (
        task.pending_fix_dispatch,
        task.fix_dispatch_session_id,
        task.fix_dispatch_launched_worker,
        task.usage_limit_act,
    )
    if any(value is not None for value in in_flight):
        return "row_held"
    return "pin_unsettled" if task.adopted_repin_due else None


def _check_base(
    task: TicketTask,
    facts: RecoveryFacts,
    rows: Sequence[TicketTask],
    tree: Path | None,
    digest: str | None,
) -> OwnedPark | str:
    """The owned park, or the first base refusal."""
    refusal = _park_refusal(task, facts)
    if refusal is not None:
        return refusal
    owned = _owned_park(task, facts, rows, tree, digest)
    if owned is None:
        return "ownership_unproven"
    return _held_refusal(task, owned.session) or owned


def _plan_paths_unreadable(tree: Path) -> bool:
    """Whether ``.cw`` or a plan file is a link or not what it should be."""
    cw_dir = tree / CW_DIRECTORY
    if cw_dir.is_symlink() or (cw_dir.exists() and not cw_dir.is_dir()):
        return True
    paths = (cw_dir / name for name in PLAN_ARTIFACT_NAMES)
    return any(
        os.path.lexists(path) and (path.is_symlink() or not path.is_file())
        for path in paths
    )


def _replan_refusal(facts: RecoveryFacts, tree: Path) -> str | None:
    refusal = plan_return_refusal(facts.stages, facts.plan_backend)
    if refusal is not None:
        return refusal
    return "plan_unreadable" if _plan_paths_unreadable(tree) else None


def signed_plan(
    task: TicketTask, owned: OwnedPark, plan_text: str | None
) -> PlanSignature | str:
    """The signature of the unchanged plan in its own worktree, or a refusal."""
    signature = task.plan_signature
    if signature is None or task.plan_approved_at is None:
        return "plan_unsigned"
    if signature.human_required and not (
        signature.mechanism == "operator" and signature.actor
    ):
        return "human_signature_unproven"
    if plan_text is None:
        return "plan_unreadable"
    fingerprint = compute_plan_draft_fingerprint(plan_text)
    if not (
        fingerprint == signature.plan_fingerprint == task.plan_approved_fingerprint
        and parse_plan_files_modified(plan_text) == signature.files
    ):
        return "plan_changed"
    configured = worktree_path_for(owned.client, owned.branch)
    if not Path(signature.worktree) == owned.worktree == configured:
        return _WORKTREE_MISMATCH
    return signature


def _policy_refusal(owned: OwnedPark, signature: PlanSignature) -> str | None:
    scope_policy = installed_scope_policy(owned.worktree)
    if scope_policy is None or signature.scope_policy is None:
        return "scope_gate_unavailable"
    if (
        review_policy_fingerprint(owned.client.review) != signature.review_policy
        or scope_policy != signature.scope_policy
    ):
        return "policy_changed"
    return None


def has_prior_grant(task: TicketTask, signature: PlanSignature) -> bool:
    """Whether a grant the next spawn could carry widens the signed fence."""
    identity = (task.client, task.ticket_id, task.created_at)
    granted = set(task.scope_drift_approved_extra_files or [])
    for grant in task.scope_grants:
        if (
            grant.client,
            grant.ticket_id,
            grant.row_created_at,
        ) == identity and grant.plan_fingerprint == task.plan_approved_fingerprint:
            granted.update(grant.paths)
    return not granted <= set(signature.files)


def _episode_bindings(
    task: TicketTask, owned: OwnedPark, paths: list[str] | None
) -> list[BoundBlocker]:
    """Bindings that name this park, head, signed plan and park paths."""
    signature = task.plan_signature
    if signature is None or paths is None:
        return []
    wanted = (
        owned.session_id,
        owned.parked_at,
        owned.digest,
        owned.head_sha,
        signature.plan_fingerprint,
        paths,
    )
    return [
        BoundBlocker(entry, binding)
        for entry in task.merge_prerequisites
        for binding in entry.scope_blockers
        if (
            binding.session_id,
            binding.parked_at,
            binding.blocker_digest,
            binding.head_sha,
            binding.plan_fingerprint,
            binding.park_extra_files,
        )
        == wanted
    ]


def _blocker_refusal(task: TicketTask, matched: list[BoundBlocker]) -> str | None:
    others = [
        entry
        for entry in unsatisfied(task.merge_prerequisites)
        if all(entry is not bound.entry for bound in matched)
    ]
    if task.blocked_on_pr is not None or others:
        return "external_blocker_open"
    if not matched:
        return "blocker_unrecorded"
    return "blocker_not_sole" if len(matched) > 1 else None


def _authority_refusal(
    task: TicketTask,
    facts: RecoveryFacts,
    signature: PlanSignature,
    matched: list[BoundBlocker],
) -> str | None:
    """The backend, the grants and the recorded blocker a retry relies on."""
    if facts.impl_backend not in RETRY_IMPL_BACKENDS:
        return CAUSE_BACKEND_UNSUPPORTED
    if has_prior_grant(task, signature):
        return "prior_grant"
    return _blocker_refusal(task, matched)


def _retry_refusal(
    task: TicketTask,
    facts: RecoveryFacts,
    owned: OwnedPark,
    plan_text: str | None,
    matched: list[BoundBlocker],
) -> str | None:
    """The retry-only checks, first failure wins."""
    if Stage.IMPL not in facts.stages:
        return "stage_unavailable"
    if facts.session_archived:
        return "session_pruned"
    signature = signed_plan(task, owned, plan_text)
    if isinstance(signature, str):
        return signature
    return _policy_refusal(owned, signature) or _authority_refusal(
        task, facts, signature, matched
    )


def recovery_snapshot(
    task: TicketTask, facts: RecoveryFacts, rows: Sequence[TicketTask]
) -> RecoverySnapshot:
    """Read a park's token and the refusal of each recovery action.

    *rows* is the whole queue. Reads files only: no subprocess, no write.
    """
    session = facts.session
    tree = park_worktree(task, session)
    digest = task.park_blocker_digest or session_blocker_digest(task.ticket_id, session)
    base_branch = resolve_base_branch(facts.client, task)
    details = None if session is None else park_blocker(task, session)
    paths = exact_scope_paths(details or "") or None
    token = _recovery_token(task, facts, tree, park_episode(task), digest, base_branch)
    checked = _check_base(task, facts, rows, tree, digest)
    if isinstance(checked, str):
        refused: dict[ScopeRecoveryAction, str | None] = {
            REPLAN: checked,
            RETRY: checked,
        }
        return RecoverySnapshot(
            token, refused, checked, None, paths, base_branch, None, None
        )
    plan = read_plan_file(checked.worktree / CW_DIRECTORY / PLAN_FILE_NAME)
    plan_text = None if plan is None else plan.text
    matched = _episode_bindings(task, checked, paths)
    retry = _retry_refusal(task, facts, checked, plan_text, matched)
    refusals: dict[ScopeRecoveryAction, str | None] = {
        REPLAN: _replan_refusal(facts, checked.worktree),
        RETRY: retry,
    }
    bound = matched[0] if retry is None else None
    return RecoverySnapshot(
        token, refusals, None, checked, paths, base_branch, plan_text, bound
    )
