"""The address_review recipe: detect + act for changes_requested PRs (RFC 0010).

Package split (#1315, part 1 of 2). This module owns the P1/P2 ``address_review``
recipe — the review-feedback analogue of the gate recipes: it reacts to a PR
whose review came back ``changes_requested`` by dispatching an
``/address-review`` session that mechanically works the requested changes.

**P1 (GitHub #1096):** detect-only. ``_detect_address_review`` produces a
:class:`ReviewRecipeCandidate` for every dev-queue row whose ``pr_state`` carries
``attention_state == "changes_requested"``; it performs no writes.

**P2 (GitHub #1097):** the act phase. ``_act_address_review`` re-validates each
candidate under ``dev_queue_lock()``, emits ``PR_ACTION_TAKEN`` (durably, BEFORE
the spawn), and returns a deferred :class:`_DispatchJob`; ``reconcile()`` then —
strictly after BOTH ``dev_queue_lock`` and ``sessions_lock`` release (#1229) —
dispatches an ``/address-review`` session via ``spawn_create_impl``. A dispatch
``CwError`` or a precondition anomaly (unparseable PR url, unresolvable client, missing
worktree) emits ``PR_ACTION_FAILED`` instead. Emit-before-dispatch is
structural: the event fires inside the lock, every spawn strictly afterward.
GitHub #1206 adds a one-shot ``address_review_fired_at`` latch so the dispatch
fires once per changes-requested episode instead of every reconcile tick.
Since #2507 the latch is committed after the dispatch outcome
(``_commit_fired_latch``, a second ``dev_queue_lock`` transaction), not in the
act's lock hold, so a kill or interrupt between the two leaves the row armed
and the next tick re-fires; ``_repeat_fire_bound_reached`` caps those
re-fires per window.

Shared cross-recipe infrastructure (the pure ``_detect_by_attention_state``
classifier, the act-phase helpers, and the recipe/attention/payload constants)
lives in ``cw.reconcile.review_recipes._shared``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple

from cw.dev_queue import dev_queue_lock, load_dev_queue, save_dev_queue
from cw.exceptions import CwError, WorkerLaunchedError
from cw.models import resolve_base_branch
from cw.models.worktree_isolation_rule import WORKTREE_ISOLATION_RULE
from cw.opencode_runner import HOST_KILL_RULE
from cw.pr_hydrate import _parse_pr_url
from cw.reconcile.review_recipes._shared import (
    _ATTENTION_CHANGES_REQUESTED,
    _PAYLOAD_KEY_REVIEW_DECISION,
    RECIPE_ADDRESS_REVIEW,
    ReviewRecipeCandidate,
    _clear_ended_episodes,
    _commit_fired_latch,
    _detect_by_attention_state,
    _emit_pr_action_failed,
    _find_review_task,
    _record_pr_action_taken,
    _repeat_fire_bound_reached,
    _repo_guard_allows,
    _review_payload_base,
    _skip_with_anomaly,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import ClientConfig, OrchestratorConfig, TicketTask
    from cw.reconcile.review_recipes._shared import RepoSlugs


_log = logging.getLogger("cw.reconcile.review_recipes")


class _DispatchJob(NamedTuple):
    """Deferred dispatch job built inside dev_queue_lock(), run after release.

    A NamedTuple (not a bare positional tuple) so call sites access fields by
    name — two adjacent same-typed str fields (ticket_id, lane) made a
    positional reorder a silent, type-checker-invisible bug.

    ``client`` and ``fired_at`` (#2507) let the post-dispatch commit find the
    row and stamp ``address_review_fired_at`` with the prepare-time ``now``.
    """

    client_cfg: ClientConfig
    worktree: Path
    pr_number: int
    ticket_id: str
    lane: str
    payload_base: dict[str, object]
    client: str
    fired_at: datetime
    base_branch: str


def _detect_address_review(
    tasks: list[TicketTask],
    *,
    clients: dict[str, ClientConfig],
    config: OrchestratorConfig,
) -> list[ReviewRecipeCandidate]:
    """Detect changes_requested PRs for the address_review recipe (RFC 0010 P1)."""
    return _detect_by_attention_state(
        tasks,
        clients=clients,
        config=config,
        attention_state=_ATTENTION_CHANGES_REQUESTED,
        recipe=RECIPE_ADDRESS_REVIEW,
    )


def _address_review_slug_dir(task: TicketTask) -> Path | None:
    """The worktree the cross-repo guard resolves, or None when missing/absent.

    The single source of truth for both reconcile's lockless repo-slug
    pre-pass (#2564) and ``_prepare_dispatch_job``'s missing-worktree check.
    """
    wt = task.worktree_path
    if wt is None or not wt.exists():
        return None
    return wt


def _prepare_dispatch_job(
    task: TicketTask,
    session_id: str | None,
    clients: dict[str, ClientConfig],
    now: datetime,
    *,
    repo_slugs: RepoSlugs,
    config: OrchestratorConfig | None = None,
    repeat_fire_counts: dict[tuple[str, str, str], int] | None = None,
) -> _DispatchJob | None:
    """Re-validate a re-loaded row under the lock; emit + build its dispatch job.

    Returns ``None`` to skip. Two skip flavours:

    * **Silent** (no event) when the row is stale — ``pr_state`` gone or no
      longer ``changes_requested`` (a concurrent re-review can have moved it on
      between detect and act) — OR already fired this episode
      (``address_review_fired_at`` is not None; not an anomaly, mirrors
      ``_prepare_auto_fix_ci_job``'s already-fired check).
    * **Anomaly** (emits ``PR_ACTION_FAILED`` + a warning) when the PR url is
      unparseable/absent, the client is unresolvable, the worktree is
      missing, or its origin is another repo — a fail-safe correction,
      never a silent drop.
    * **Deferred** (no event, logged at INFO) when *repo_slugs* holds no
      slug for the worktree (#2564), or when the repeat-fire bound is reached
      (#2507, ``_repeat_fire_bound_reached``): the latch stays armed, so a
      later tick retries it.

    Otherwise records ``PR_ACTION_TAKEN`` (emit-before-dispatch) from the
    RE-LOADED row and returns the deferred dispatch job. It does NOT stamp the
    ``address_review_fired_at`` latch (#2507): ``_dispatch_address_review``
    commits it after the dispatch outcome, with the job's ``fired_at`` (*now*).
    ``session_id`` is the originating candidate's — the event fires before the
    new spawn exists, so it can't carry a session id that doesn't exist yet.
    """
    pr_state = task.pr_state
    if (
        pr_state is None
        or pr_state.attention_state != _ATTENTION_CHANGES_REQUESTED
        or task.address_review_fired_at is not None
    ):
        return None  # stale or already-fired — silent skip
    payload_base = _review_payload_base(
        task,
        session_id,
        RECIPE_ADDRESS_REVIEW,
        {_PAYLOAD_KEY_REVIEW_DECISION: pr_state.review_decision},
    )
    parsed = _parse_pr_url(task.pr_url) if task.pr_url is not None else None
    if task.pr_url is None or parsed is None:
        _skip_with_anomaly(
            payload_base,
            error=f"unparseable or missing pr_url: {task.pr_url!r}",
            ticket_id=task.ticket_id,
        )
        return None
    client_cfg = clients.get(task.client)
    if client_cfg is None:
        _skip_with_anomaly(
            payload_base,
            error=f"client {task.client!r} not resolvable",
            ticket_id=task.ticket_id,
        )
        return None
    wt = _address_review_slug_dir(task)
    # Why fail LOUD on a missing/stale worktree: ported review-monitor lesson
    # (session:8f738500, "Stale git worktrees cause check to fail silently") —
    # review_monitor's git diff/fetch against a deleted worktree failed SILENTLY,
    # so an /address-review dispatch would run against nothing with no signal.
    # Here an absent worktree_path emits a durable PR_ACTION_FAILED correction
    # (never a silent skip). See tests/test_reconcile_review_recipes.py::
    # test_missing_worktree_emits_pr_action_failed.
    if wt is None:
        _skip_with_anomaly(
            payload_base,
            error=f"worktree_path missing or absent: {task.worktree_path!r}",
            ticket_id=task.ticket_id,
        )
        return None
    # GitHub #1198 — cross-repo dispatch guard. The worktree's origin remote can
    # resolve to a different repo than the PR's, so dispatching /address-review
    # here would run in the wrong workspace. The slug was resolved before
    # sessions_lock was taken (#2564); this lookup runs no git. The
    # repeat-fire bound (#2507) runs last, after every validity check and just
    # before PR_ACTION_TAKEN, so a suppressed job emits nothing.
    if not _repo_guard_allows(
        task,
        payload_base,
        repo_slugs,
        pr_repo=parsed[0],
        git_dir=wt,
        location="worktree origin",
    ) or _repeat_fire_bound_reached(
        task,
        RECIPE_ADDRESS_REVIEW,
        config=config,
        repeat_fire_counts=repeat_fire_counts,
    ):
        return None
    _record_pr_action_taken(
        payload_base,
        task.client,
        task.ticket_id,
        RECIPE_ADDRESS_REVIEW,
        config=config,
        repeat_fire_counts=repeat_fire_counts,
        lane=task.lane,
    )
    return _DispatchJob(
        client_cfg=client_cfg,
        worktree=wt,
        pr_number=parsed[1],
        ticket_id=task.ticket_id,
        lane=task.lane,
        payload_base=payload_base,
        client=task.client,
        fired_at=now,
        base_branch=resolve_base_branch(client_cfg, task),
    )


def _dispatch_address_review(job: _DispatchJob) -> str | None:
    """Dispatch one ``/address-review`` session (post-lock); ``ticket_id`` or None.

    Runs strictly AFTER ``dev_queue_lock()`` releases (mirrors
    ``gate_recipes._post_auto_approve_comment`` running post-lock), so the spawn
    never nests THAT flock. The function-local ``spawn_create_impl`` import
    breaks the ``cw.spawn`` ↔ ``cw.reconcile`` cycle. Passes NO ``task=`` kwarg
    (Resolution 6: no dev-queue correlation) and ``headless=False``: the skill
    emits no sentinel, so a headless session would never complete (#2031). On
    ``CwError`` emits a durable ``PR_ACTION_FAILED`` correction and returns
    ``None`` — one candidate's failure never aborts the loop. The exception is
    :class:`~cw.exceptions.WorkerLaunchedError` (#2502): the worker launched
    and only a later spawn step failed, so it logs a WARNING, emits no
    ``PR_ACTION_FAILED`` and returns ``ticket_id`` as a success would.

    All three outcomes then commit the one-shot latch
    (``_commit_address_review_latch``, #2507): the outcome is decided, so the
    episode latches, keeping the "PR_ACTION_FAILED is the visible signal, no
    retry" posture for a ``CwError``. That includes a
    ``HookContextConflictError`` raised because the worktree's previous worker
    is still recorded live, which is what turns a retry after a lost commit
    into a recorded refusal rather than a duplicate worker. An interrupt or
    kill before the commit leaves the latch armed for the next tick.

    ``sessions_lock`` is a separate lock from ``dev_queue_lock``, and
    ``spawn_create_impl`` acquires it. Since #1229 this function is called only
    from ``review_recipes.core.dispatch_deferred_review_jobs``, which
    ``cw.reconcile.core.reconcile()`` invokes AFTER its own ``sessions_lock()``
    hold releases (the same hoist ``fix_dispatch.run_fix_dispatch`` got in
    #2064) — so the spawn no longer trips ``CwLockReentrancyError``. Any
    exception other than ``CwError`` is not handled here; the dispatcher
    isolates it per job. Do not
    call it from inside a ``sessions_lock()`` hold: the guard would raise and
    the ``except CwError`` below would silently swallow it.
    """
    from cw.spawn import spawn_create_impl

    acted: str | None = job.ticket_id
    try:
        spawn_create_impl(
            client=job.client_cfg,
            worktree=job.worktree,
            # The PR number stays the command argument. The rules follow: the
            # session is already isolated (#4595), and headless=False leaves
            # cw guard-host-kill off it (#4062).
            prompt=(
                f"/address-review {job.pr_number}\n\n{WORKTREE_ISOLATION_RULE}"
                f"\n\n{HOST_KILL_RULE}"
            ),
            label=f"address-review-{job.pr_number}",
            # Why: /address-review emits no AUTO_DEV_RESULT and owns no dev-queue
            # row. Since ADR-0014 a headless session without a sentinel defers
            # forever in the Stop hook (_handle_headless_no_sentinel), so it would
            # never reach a terminal state and would pin its host slot and its
            # worktree (cw worktree gc: SKIP_LIVE). Mirrors dispatch_fix_agent
            # (#2031).
            headless=False,
            ticket_id=job.ticket_id,
            lane=job.lane,
            base_branch=job.base_branch,
        )
    except WorkerLaunchedError as exc:
        # Must precede ``except CwError`` (#2502): the worker is live and
        # spawn_create_impl already paged, so this is not a failed action.
        _log.warning(
            "review_recipe_worker_launched ticket=%s pr=%s session=%s",
            job.ticket_id,
            job.pr_number,
            exc.session_id,
            exc_info=True,
        )
    except CwError as exc:
        _log.warning(
            "review_recipe_dispatch_failed ticket=%s pr=%s",
            job.ticket_id,
            job.pr_number,
            exc_info=True,
        )
        _emit_pr_action_failed(
            job.payload_base, error=str(exc), ticket_id=job.ticket_id
        )
        acted = None
    _commit_address_review_latch(job)
    return acted


def _clear_address_review_fired(task: TicketTask) -> None:
    task.address_review_fired_at = None


def _stamp_address_review_fired(task: TicketTask, at: datetime) -> None:
    task.address_review_fired_at = at


def _commit_address_review_latch(job: _DispatchJob) -> bool:
    """Commit *job*'s ``address_review_fired_at`` after its outcome (#2507)."""
    return _commit_fired_latch(
        ticket_id=job.ticket_id,
        client=job.client,
        recipe=RECIPE_ADDRESS_REVIEW,
        fired_at=job.fired_at,
        set_fired_at=_stamp_address_review_fired,
    )


def _act_address_review(
    candidates: list[ReviewRecipeCandidate],
    *,
    clients: dict[str, ClientConfig],
    repo_slugs: RepoSlugs,
    now: datetime | None = None,
    config: OrchestratorConfig | None = None,
    repeat_fire_counts: dict[tuple[str, str, str], int] | None = None,
) -> list[_DispatchJob]:
    """Act phase: re-validate under lock, emit PR_ACTION_TAKEN, defer dispatch.

    Mirrors ``gate_recipes._act_auto_approve_review``'s shape (lock / re-load /
    re-check / emit-before-action / deferred side-effect after lock release).
    Under one ``dev_queue_lock()``:

    1. **Episode-end clear** — scan every freshly-loaded row and clear
       ``address_review_fired_at`` where it is set but the current ``pr_state``
       is None or no longer ``changes_requested`` (the episode ended; this
       re-arms the latch for a genuine future re-entry). Runs regardless of
       whether *candidates* is empty.
    2. **Fire** — for each candidate, ``_prepare_dispatch_job`` re-validates,
       applies the repeat-fire bound, and emits ``PR_ACTION_TAKEN``. It does
       not stamp the latch (#2507): the dispatch commits it after the outcome.

    Clearing the latch IS a dev-queue write (GitHub #1206 — a latch field, not
    a status transition), so the store is saved only when the episode-end
    clear changed a row; firing writes nothing here. Every
    ``spawn_create_impl`` runs strictly after the lock releases, so the
    dispatch never nests the flock
    (guaranteeing no self-deadlock) and ``PR_ACTION_TAKEN`` is always durable
    before its spawn. "After the lock releases" means BOTH locks since #1229:
    ``dev_queue_lock`` here, and ``sessions_lock`` via the caller deferral
    below.

    ``clients`` is the caller's snapshot (mirrors ``run_gate_recipes`` loading
    ``load_effective_clients()`` once and threading it down) rather than a
    second ``load_effective_clients()`` read taken inside the lock — clients.yaml
    has no locking relationship to the dev-queue store, so re-reading it there
    only extends the flock's hold time for no consistency benefit.

    ``repo_slugs`` holds the worktree origin slugs ``reconcile()`` resolved
    before taking ``sessions_lock`` (#2564), so the cross-repo guard here runs
    no git; a worktree it lacks defers that candidate to the next tick.

    This function does NOT dispatch (#1229): it returns the deferred jobs and
    ``reconcile()`` runs them via ``_dispatch_address_review`` after
    ``sessions_lock`` releases, because ``spawn_create_impl`` re-acquires that
    lock and would otherwise raise ``CwLockReentrancyError``.
    ``run_review_recipes`` calls it only for the live dispatch loop's
    ``reconcile()`` (the one caller that drains the jobs); for any other caller
    it is not run, so no ``PR_ACTION_TAKEN`` is emitted for a spawn nobody
    performs.

    Returns the deferred dispatch jobs (one per candidate that passed
    re-validation); the caller owns executing them.
    """
    resolved_now = now if now is not None else datetime.now(UTC)
    # Keyed on (ticket_id, client): ticket_id alone is a per-repo GitHub issue
    # number, not globally unique across this multi-tenant system's clients.
    by_key = {(c.ticket_id, c.client): c for c in candidates}
    dispatch_jobs: list[_DispatchJob] = []
    with dev_queue_lock():
        store = load_dev_queue()
        changed = _clear_ended_episodes(
            store,
            attention_state=_ATTENTION_CHANGES_REQUESTED,
            get_fired_at=lambda t: t.address_review_fired_at,
            clear_fired_at=_clear_address_review_fired,
        )
        for candidate in by_key.values():
            task = _find_review_task(store, candidate.ticket_id, candidate.client)
            if task is None:
                continue
            job = _prepare_dispatch_job(
                task,
                candidate.session_id,
                clients,
                resolved_now,
                repo_slugs=repo_slugs,
                config=config,
                repeat_fire_counts=repeat_fire_counts,
            )
            if job is not None:
                dispatch_jobs.append(job)
        if changed:
            save_dev_queue(store)
    return dispatch_jobs
