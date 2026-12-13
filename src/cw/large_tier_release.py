"""What clears finalize's large-tier ship check, per lane (#4209).

Step 4.0 refuses to ship a ``large``-tier ticket unless a review approval is
recorded for the head (:mod:`cw.review_approval`). The ``large_tier_release``
setting (:mod:`cw.models.large_tier_release`) lets a lane name what else may
stand in for it. This module is the one place that rule lives; the three
consumers of the approval predicate call :func:`evaluate_large_tier_release`
so they cannot disagree:

- ``cw review check-approval`` (finalize Step 4.0), through
  the probe it builds from the worker's context;
- the dispatch claim gate (:mod:`cw.dispatch.review_approval_gate`) and the
  repair fence (:mod:`cw.reconcile.review_recipes.repair_fence`), through
  :class:`RowAttestation`, which reads the row's own attestation.

``approval`` is today's behaviour, byte for byte. ``off`` makes a ``large`` tier
never block. ``attestation`` first asks the approval predicate; only when that
parks (never on a transient git fault) does it ask whether the row's review
sign-off attestation clears the check. Every condition below must hold, and any
failure leaves the approval park exactly as it was, with the reason appended to
its detail:

1. ``cw review attestation check`` is ``valid`` for the shipping head
   (:func:`cw.review_approval.evaluate_review_attestation` decides coverage,
   never a sha comparison here);
2. ``engine`` is set and equals the client's configured review engine skill, so
   a generic (engine-less) review never counts;
3. ``verdict`` is ``PASS`` and ``counts.must_fix`` is 0;
4. ``overrides`` is empty;
5. ``written_at`` is no more than :data:`ATTESTATION_MAX_AGE` old (and not dated
   in the future beyond clock skew).

The setting and the engine come from the live, cw-owned client config, never
from the worker-writable context. Lockless: git runs only inside the shared
predicates, each call with a timeout. Nothing here raises for a bad claim.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, NamedTuple

from pydantic import ValidationError

from cw._git import LOCAL_GIT_TIMEOUT_SECONDS
from cw.auto_dev_result import SCOPE_TIER_LARGE
from cw.models.large_tier_release import (
    DEFAULT_LARGE_TIER_RELEASE,
    LARGE_TIER_RELEASE_ATTESTATION,
    LARGE_TIER_RELEASE_OFF,
    SOURCE_CLIENT,
    SOURCE_DEFAULT,
    SOURCE_LANE,
    LargeTierRelease,
)
from cw.models.review_attestation import ReviewAttestation
from cw.review_approval import (
    APPROVAL_ATTESTED,
    APPROVAL_NOT_REQUIRED,
    APPROVAL_RECORDED,
    ApprovalInputs,
    ApprovalVerdict,
    evaluate_review_approval,
    evaluate_review_attestation,
)
from cw.review_attestation_tolerance import renumber_patterns_for
from cw.review_convergence import review_move_tolerance

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from cw.models import ClientConfig, TicketTask
    from cw.models.client import RenumberPattern
    from cw.review_convergence import MergeTolerance

#: Condition 5: the oldest an attestation may be and still release a ship.
ATTESTATION_MAX_AGE: Final = timedelta(days=14)
#: A ``written_at`` this far ahead of the clock is a bad claim, not a fresh one.
ATTESTATION_FUTURE_SKEW: Final = timedelta(minutes=5)

#: The one-line rule names ``cw review check-approval`` prints on stderr and
#: finalize carries as friction (``large_tier_rule: <name>``).
RULE_TIER_SMALL: Final = "tier_small"
RULE_RELEASE_OFF: Final = "release_off"
RULE_APPROVAL_RECORDED: Final = "approval_recorded"
RULE_ATTESTATION_VALID: Final = "attestation_valid"
RULE_PARK_PREFIX: Final = "park_"
RULE_LINE_PREFIX: Final = "REVIEW_APPROVAL_RULE: "
FRICTION_PREFIX: Final = "large_tier_rule: "
_OFF_DETAIL: Final = (
    "large_tier_release is off for this lane: the tier never blocks finalize"
)


class ResolvedRelease(NamedTuple):
    """The release mode in force for a lane, and which tier of config set it."""

    mode: LargeTierRelease
    source: str


class ReleaseCheck(NamedTuple):
    """Whether the attestation clears the check, and why not when it does not."""

    released: bool
    reason: str


def resolve_large_tier_release(
    client: ClientConfig | None, lane: str | None
) -> ResolvedRelease:
    """The release mode for *lane* on *client*: lane, then client, then default.

    Robust to a missing client or a lane the client does not declare: either
    falls through to the next tier with no exception, so a row whose config
    cannot be read keeps today's ``approval`` behaviour.
    """
    if client is None:
        return ResolvedRelease(DEFAULT_LARGE_TIER_RELEASE, SOURCE_DEFAULT)
    for lane_cfg in client.effective_lanes:
        if lane_cfg.name == lane and lane_cfg.large_tier_release is not None:
            return ResolvedRelease(lane_cfg.large_tier_release, SOURCE_LANE)
    if client.large_tier_release is not None:
        return ResolvedRelease(client.large_tier_release, SOURCE_CLIENT)
    return ResolvedRelease(DEFAULT_LARGE_TIER_RELEASE, SOURCE_DEFAULT)


def _engine_problem(engine: str | None, configured: str | None) -> str | None:
    """Condition 2: the attestation names the client's configured engine."""
    if engine is None:
        return "the attestation names no review engine (a generic review never counts)"
    if configured is None:
        return "the client configures no review engine"
    if engine != configured:
        return (
            f"the attestation's engine {engine!r} is not the client's "
            f"configured review engine {configured!r}"
        )
    return None


def _outcome_problem(att: ReviewAttestation) -> str | None:
    """Conditions 3 and 4: a PASS with no MUST_FIX and no operator override."""
    if att.verdict != "PASS":
        return f"the attestation's verdict is {att.verdict!r}, not PASS"
    if att.counts.must_fix != 0:
        return f"the attestation records {att.counts.must_fix} unresolved MUST_FIX"
    if att.overrides:
        return f"the attestation records {len(att.overrides)} operator override(s)"
    return None


def _age_problem(age: timedelta) -> str | None:
    """Condition 5: written within :data:`ATTESTATION_MAX_AGE`, not in the future."""
    if age > ATTESTATION_MAX_AGE:
        return (
            f"the attestation was written {age.days} days ago; the limit is "
            f"{ATTESTATION_MAX_AGE.days}"
        )
    if age < -ATTESTATION_FUTURE_SKEW:
        return "the attestation is dated in the future"
    return None


def attestation_release_problem(
    att: ReviewAttestation,
    *,
    configured_engine: str | None,
    now: datetime,
) -> str | None:
    """Why *att* cannot release a ship (conditions 2 to 5), or None when it can.

    Condition 1 (the head) is the caller's: it needs git.
    """
    return (
        _engine_problem(att.engine, configured_engine)
        or _outcome_problem(att)
        or _age_problem(now - att.written_at)
    )


def check_attestation_release(
    raw: object,
    *,
    expected_ticket: str | None,
    expected_client: str | None,
    configured_engine: str | None,
    repo: Path,
    head_sha: str | None,
    merge_tolerance_for: Callable[[str], MergeTolerance | None],
    renumber_patterns: Sequence[RenumberPattern],
    now: datetime | None = None,
) -> ReleaseCheck:
    """Apply all five conditions to the attestation claim *raw* for *head_sha*."""
    verdict = evaluate_review_attestation(
        raw,
        expected_ticket=expected_ticket,
        expected_client=expected_client,
        repo=repo,
        head_sha=head_sha,
        merge_tolerance_for=merge_tolerance_for,
        renumber_patterns=renumber_patterns,
    )
    if not verdict.valid:
        return ReleaseCheck(False, f"attestation check is {verdict.token}")
    try:
        att = ReviewAttestation.model_validate(raw)
    except ValidationError:
        return ReleaseCheck(False, "the attestation could not be read")
    problem = attestation_release_problem(
        att, configured_engine=configured_engine, now=now or datetime.now(UTC)
    )
    if problem is not None:
        return ReleaseCheck(False, problem)
    return ReleaseCheck(True, f"attestation of {att.head_sha} covers {head_sha}")


def configured_engine_skill(client: ClientConfig | None) -> str | None:
    """The client's configured review engine skill, or None without one."""
    if client is None or client.review.engine is None:
        return None
    return client.review.engine.skill


def tolerance_resolver(
    client: ClientConfig | None, worktree: Path | None, base_branch: str | None
) -> Callable[[str], MergeTolerance | None]:
    """``merge_tolerance_for`` for the live *client*, with the row's merge base.

    Strict (``None``) without a worktree to read the ledger from. The merge
    target is the row's base when it has one, as ``cw review attestation check``
    does.
    """

    def tolerance_for(sha: str) -> MergeTolerance | None:
        if worktree is None:
            return None
        tolerance = review_move_tolerance(client, worktree, reviewed_sha=sha)
        if tolerance is None or not base_branch:
            return tolerance
        return dataclasses.replace(tolerance, base_branch=base_branch)

    return tolerance_for


class RowAttestation(NamedTuple):
    """What a queue row contributes to the attestation check, copied off the row.

    The attestation is read off the row, which cw alone writes, so unlike the
    context copy it is not a worker claim; ticket and client are still
    cross-checked by the shared verdict. Building one runs no subprocess, so it
    is safe under a queue lock.
    """

    attestation: ReviewAttestation | None
    ticket_id: str
    client_name: str
    client: ClientConfig
    worktree: Path | None
    base_branch: str | None

    def probe(self, *, repo: Path, head_sha: str | None) -> Callable[[], ReleaseCheck]:
        """The lazy attestation check for *head_sha* judged in *repo*."""

        def run() -> ReleaseCheck:
            if self.attestation is None:
                return ReleaseCheck(False, "the row has no review attestation")
            return check_attestation_release(
                self.attestation.model_dump(mode="json"),
                expected_ticket=self.ticket_id,
                expected_client=self.client_name,
                configured_engine=configured_engine_skill(self.client),
                repo=repo,
                head_sha=head_sha,
                merge_tolerance_for=tolerance_resolver(
                    self.client, self.worktree, self.base_branch
                ),
                renumber_patterns=renumber_patterns_for(self.client),
            )

        return run


def row_attestation(
    task: TicketTask,
    client: ClientConfig,
    *,
    worktree: Path | None,
    base_branch: str | None,
) -> RowAttestation:
    """The row-side attestation inputs for the claim gate and the repair fence."""
    return RowAttestation(
        attestation=task.review_attestation,
        ticket_id=task.ticket_id,
        client_name=task.client,
        client=client,
        worktree=worktree,
        base_branch=base_branch,
    )


def evaluate_large_tier_release(
    inputs: ApprovalInputs,
    *,
    release: LargeTierRelease,
    attestation: Callable[[], ReleaseCheck] | None,
    repo: Path,
    head_sha: str | None,
    timeout: float = LOCAL_GIT_TIMEOUT_SECONDS,
) -> ApprovalVerdict:
    """Step 4.0 for *head_sha* under the lane's *release* mode. Never raises.

    ``off`` clears an explicit ``large`` tier outright. ``attestation`` runs
    *attestation* (a lazy probe, so no git runs unless it is needed) only for a
    ``large`` tier whose approval verdict is a definite park: a transient git
    fault stays a fault, and a pass needs no help. ``approval`` is
    :func:`cw.review_approval.evaluate_review_approval` unchanged.
    """
    is_large = inputs.tier == SCOPE_TIER_LARGE
    if is_large and release == LARGE_TIER_RELEASE_OFF:
        return ApprovalVerdict(APPROVAL_NOT_REQUIRED, _OFF_DETAIL)
    verdict = evaluate_review_approval(
        inputs, repo=repo, head_sha=head_sha, timeout=timeout
    )
    if (
        verdict.passed
        or verdict.transient
        or not is_large
        or release != LARGE_TIER_RELEASE_ATTESTATION
        or attestation is None
    ):
        return verdict
    checked = attestation()
    if checked.released:
        return ApprovalVerdict(
            APPROVAL_ATTESTED,
            f"{checked.reason} (large_tier_release=attestation; "
            f"approval was {verdict.token})",
        )
    return verdict._replace(
        detail=f"{verdict.detail}; attestation does not release: {checked.reason}"
    )


def rule_name(verdict: ApprovalVerdict) -> str:
    """The rule that released or parked, in one stable word."""
    if verdict.token == APPROVAL_ATTESTED:
        return RULE_ATTESTATION_VALID
    if verdict.token == APPROVAL_RECORDED:
        return RULE_APPROVAL_RECORDED
    if verdict.token == APPROVAL_NOT_REQUIRED:
        return RULE_RELEASE_OFF if verdict.detail == _OFF_DETAIL else RULE_TIER_SMALL
    return f"{RULE_PARK_PREFIX}{verdict.token}"
