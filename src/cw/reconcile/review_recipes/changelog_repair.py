"""The repair_changelog_conflict recipe: CHANGELOG-only conflicts (#2771).

``CHANGELOG.md merge=union`` (``.gitattributes``) means a local rebase never
conflicts on CHANGELOG.md, while GitHub (which ignores merge drivers) reports
the PR ``CONFLICTING`` / ``DIRTY``. Every feat/fix PR adds an ``[Unreleased]``
bullet, so an open pipeline PR goes conflicting whenever another PR lands
first, and a textual rebase after a release silently files bullets under the
released version.

This recipe repairs such a PR when its ONLY conflict is CHANGELOG.md:

- **Detect** (pure, write-free): ``merge_blocked`` rows whose PR is
  ``CONFLICTING`` + ``DIRTY`` and whose queue row is ``COMPLETED`` (shipped,
  no worker that could push concurrently). The same row is also an
  ``escalate_merge_block`` candidate: that page still fires, by design.
- **Act** (under ``dev_queue_lock``, no subprocess): the shared
  :func:`~cw.reconcile.review_recipes.repair_engine.act_repairs` with
  :data:`CHANGELOG_SPEC`; the only state is the in-process :data:`_LATCH`.
- **Clean-mode carry (#2921, #3375)**: a clean-mode row whose ledger is
  converged at the old head gets its ``last_clean_sha`` remapped to the new
  head when :func:`_prove_remap` proves the rebuilt tree unchanged
  (:mod:`~cw.reconcile.review_recipes.repair_proof`: merge-tree equality for
  every non-CHANGELOG path plus a CHANGELOG delta confined to additions the
  reviewed head itself made inside main's ``[Unreleased]`` span). It is no
  longer a per-commit ``git range-diff``, which a CHANGELOG-touching branch
  commit never passed. The default branch is pinned to one commit sha for the
  whole repair. The proof writes nothing; the engine persists the remap after
  the fence passes. An unprovable rebase is logged, the refusal reason is named
  on the unarmed page, and the PR ends unarmed, as before. The disposition of a
  refusal is not load-bearing: only its detail is surfaced.
- **Dispatch** (post-lock,
  :func:`~cw.reconcile.review_recipes.repair_engine.dispatch_repair`): the
  engine fetches and derives the conflict set; this module's strategy
  requires it to be exactly ``{CHANGELOG.md}``, rebuilds CHANGELOG.md
  structurally (:func:`cw.changelog_rebuild.rebuild_changelog`), rebases the
  rest in a detached scratch tree, verifies the non-CHANGELOG diff is
  unchanged and runs the freeze gate. The engine then disarms, force-pushes
  with a lease, emits ``PR_ACTION_TAKEN`` and re-arms behind the
  review-approval and tip fence, or leaves the PR unarmed and pages.

Every non-success exit emits ``PR_ACTION_FAILED`` with a
:class:`~cw.repair_disposition.RepairDisposition`; the row's status is never
changed. Not in ``RECIPE_ATTENTION_STATES`` / ``RECIPE_FIRED_AT_GETTERS``: it
has no persisted ``*_fired_at`` latch for the doctor liveness check to read.
No LLM session is spawned, so usage limits do not apply.

Leaf module: depends only on ``_shared``, ``repair_engine``, ``repair_git``,
``repair_proof`` and ``cw.changelog_rebuild`` (plus ``cw`` infrastructure). Module-level
imports only.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, NamedTuple

from cw.changelog_rebuild import ChangelogRebuildError, rebuild_changelog
from cw.lane_pause import iso_z, utc_now_seconds
from cw.reconcile.review_recipes import repair_proof
from cw.reconcile.review_recipes._shared import (
    _ATTENTION_MERGE_BLOCKED,
    _EVIDENCE_NEW_SHA,
    RECIPE_REPAIR_CHANGELOG_CONFLICT,
    _detect_by_attention_state,
)
from cw.reconcile.review_recipes.repair_engine import (
    AttemptLatch,
    RepairSpec,
    Staged,
    act_repairs,
    is_repair_shape,
)
from cw.reconcile.review_recipes.repair_git import (
    CHANGELOG,
    RepairStopError,
    _commit_rebuilt,
    _head_sha,
    _pin_default_sha,
    _probe_arm_script,
    _read_three_blobs,
    _rebase_onto,
    _run_changelog_gate,
    _verify_non_changelog_identical,
)
from cw.repair_disposition import RepairDisposition
from cw.review_convergence import CleanShaRemap

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import ClientConfig, OrchestratorConfig, TicketTask
    from cw.reconcile.review_recipes._shared import RepoSlugs, ReviewRecipeCandidate
    from cw.reconcile.review_recipes.repair_engine import (
        GuardTarget,
        Prepared,
        RepairJob,
        RepairState,
    )

_logger = logging.getLogger("cw.reconcile.review_recipes")

_CONFLICT_KIND = "changelog_only_candidate"
_UNARMED_ATTENTION_REASON = "changelog_repair_unarmed"

_LATCH = AttemptLatch()


def _detect_repair_changelog_conflict(
    tasks: list[TicketTask],
    *,
    clients: dict[str, ClientConfig],
    config: OrchestratorConfig,
) -> list[ReviewRecipeCandidate]:
    """Detect COMPLETED rows whose PR is CONFLICTING/DIRTY (pure, write-free).

    ``BEHIND`` is not a conflict; a non-COMPLETED row could have a worker
    pushing concurrently, or an approved sha a rewrite would invalidate.
    """
    return _detect_by_attention_state(
        [task for task in tasks if is_repair_shape(task)],
        clients=clients,
        config=config,
        attention_state=_ATTENTION_MERGE_BLOCKED,
        recipe=RECIPE_REPAIR_CHANGELOG_CONFLICT,
    )


class _ChangelogStaged(NamedTuple):
    """The rebuilt CHANGELOG.md, main's, and the pinned default commit (#3375)."""

    rebuilt: str
    main_text: str
    default_sha: str


def _check_changelog_only(conflicts: frozenset[str], _cfg: ClientConfig) -> None:
    """Step 5: the derived conflict set must be exactly ``{CHANGELOG.md}``."""
    if not conflicts:
        raise RepairStopError(
            RepairDisposition.CONFLICT_UNEXPLAINED,
            "GitHub reports CONFLICTING but no conflicted file was derived",
        )
    if conflicts != {CHANGELOG}:
        raise RepairStopError(
            RepairDisposition.NON_CHANGELOG_CONFLICT,
            f"conflicted files: {sorted(conflicts)}",
        )


def _stage_rewrite(job: RepairJob, prep: Prepared) -> Staged[_ChangelogStaged]:
    """Steps 6-7: rebuild CHANGELOG.md and find the arm script, pre-worktree.

    A branch bullet already present anywhere in main is not re-added (the
    idempotence rule); each one is logged here so a dropped bullet is visible.
    """
    default_sha = _pin_default_sha(
        prep.repo, prep.base_branch, prep.expected_sha, prep.merge_base
    )
    base, branch_text, main_text = _read_three_blobs(
        prep.repo, prep.merge_base, prep.expected_sha, default_sha
    )
    try:
        result = rebuild_changelog(base=base, branch=branch_text, main=main_text)
    except ChangelogRebuildError as exc:
        raise RepairStopError(exc.disposition, exc.detail) from exc
    for item in result.skipped_present:
        _logger.info(
            "changelog_repair_bullet_skipped client=%s ticket=%s subsection=%s"
            " already_in_main text=%r",
            job.client,
            job.ticket_id,
            item.subsection,
            item.normalized,
        )
    return Staged(
        arm_script=_probe_arm_script(prep.repo),
        summary=(
            f"bullets_inserted={len(result.inserted)}"
            f" bullets_skipped={len(result.skipped_present)}"
        ),
        data=_ChangelogStaged(
            rebuilt=result.text, main_text=main_text, default_sha=default_sha
        ),
    )


def _remap_eligible(job: RepairJob) -> bool:
    """A clean-mode row with a ledger and no strict-tolerance opt-out (#2921).

    ``review.default_merge_tolerance: false`` is the operator's strict opt-out;
    the carry honors it so the strict toggle is never silently overridden.
    """
    fence = job.fence
    return (
        fence.clean_mode
        and fence.ledger_path is not None
        and fence.default_merge_tolerance
    )


def _prove_remap(
    job: RepairJob,
    prep: Prepared,
    scratch: Path,
    rebased: str,
    new_sha: str,
    default_sha: str,
) -> CleanShaRemap | str:
    """The clean-sha remap for this rebase, or the refusal detail (#2921, #3375).

    Never parks: an unprovable rebase is the fail-closed path, so the PR goes
    out unarmed exactly as it did before the carry existed. Any
    ``RepairStopError`` is a refusal whatever its disposition; it is logged and
    its detail returned. Writes nothing.
    """
    try:
        commits = repair_proof.prove_tree_unchanged(
            scratch,
            prep.expected_sha,
            default_sha,
            rebased,
            new_sha,
            prep.merge_base,
        )
    except RepairStopError as stop:
        _logger.info(
            "changelog_repair_ledger_remap_skipped client=%s ticket=%s pr=%s"
            " expected_sha=%s new_sha=%s reason=%r",
            job.client,
            job.ticket_id,
            prep.pr_number,
            prep.expected_sha,
            new_sha,
            stop.detail,
        )
        return stop.detail
    return CleanShaRemap(
        at=iso_z(utc_now_seconds()),
        recipe=job.spec.recipe,
        from_sha=prep.expected_sha,
        rebased_sha=rebased,
        to_sha=new_sha,
        commits=commits,
    )


def _rewrite_changelog(
    job: RepairJob,
    prep: Prepared,
    staged: Staged[_ChangelogStaged],
    scratch: Path,
    state: RepairState,
) -> str:
    """Steps 9-12 in the scratch tree: rebase, commit, verify, gate; the new head.

    In clean mode the pre-CHANGELOG head is captured so :func:`_prove_remap`
    can prove the rebuilt tree unchanged; the proof, or its refusal detail, is
    stored on *state*. Every step takes the one pinned default commit.
    """
    default_sha = staged.data.default_sha
    _rebase_onto(
        scratch,
        default_sha,
        staged.data.main_text,
        prep.merge_base,
        prep.expected_sha,
    )
    rebased = _head_sha(scratch) if _remap_eligible(job) else None
    _commit_rebuilt(scratch, staged.data.rebuilt, job.ticket_id, prep.base_branch)
    new_sha = _head_sha(scratch)
    state.evidence[_EVIDENCE_NEW_SHA] = new_sha
    _verify_non_changelog_identical(
        scratch, prep.merge_base, prep.expected_sha, default_sha, new_sha
    )
    _run_changelog_gate(prep.repo, scratch, state.hooks.watch)
    if rebased is not None:
        proof = _prove_remap(job, prep, scratch, rebased, new_sha, default_sha)
        if isinstance(proof, str):
            state.remap_refusal = proof
        else:
            state.clean_remap = proof
    return new_sha


# The CHANGELOG recipe declares no command timeouts; its slow-job signal age.
_SLOW_AFTER_SECONDS = 600


def _slow_after_seconds(_client_cfg: ClientConfig) -> int:
    return _SLOW_AFTER_SECONDS


def _always_opted_in(_client_cfg: ClientConfig) -> bool:
    """No per-client floor: the enablement resolver alone decides (#2771)."""
    return True


CHANGELOG_SPEC: RepairSpec[_ChangelogStaged] = RepairSpec(
    recipe=RECIPE_REPAIR_CHANGELOG_CONFLICT,
    label="changelog_repair",
    conflict_kind=_CONFLICT_KIND,
    unarmed_reason=_UNARMED_ATTENTION_REASON,
    scratch_prefix=".changelog-repair-",
    unexpected=RepairDisposition.REBASE_FAILED,
    latch=_LATCH,
    hidden_changelog_conflict=True,
    record_conflicted_paths=False,
    check_conflicts=_check_changelog_only,
    stage=_stage_rewrite,
    rewrite=_rewrite_changelog,
    slow_after_seconds=_slow_after_seconds,
    client_opted_in=_always_opted_in,
)


def _act_repair_changelog_conflict(
    candidates: list[ReviewRecipeCandidate],
    *,
    clients: dict[str, ClientConfig],
    repo_slugs: RepoSlugs,
    guard_target: GuardTarget,
    config: OrchestratorConfig | None = None,
    repeat_fire_counts: dict[tuple[str, str, str], int] | None = None,
) -> list[RepairJob]:
    """Act phase: the shared :func:`act_repairs` with :data:`CHANGELOG_SPEC`.

    *guard_target* is ``auto_fix_ci._auto_fix_ci_guard_target`` (the client
    workspace), passed in by ``core`` so this leaf module imports no sibling
    recipe.
    """
    return act_repairs(
        CHANGELOG_SPEC,
        candidates,
        clients=clients,
        repo_slugs=repo_slugs,
        guard_target=guard_target,
        config=config,
        repeat_fire_counts=repeat_fire_counts,
    )
