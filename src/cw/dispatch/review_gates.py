"""The REVIEW-scoped gate table for the dispatch staged-decision router.

Every gate here answers one question about a ticket sitting at the
REVIEW->FINALIZE ship checkpoint: *may this advance unattended, or must an
operator look at it first?* Each is a ``_should_gate_for_*`` predicate paired
with a ``_park_*`` helper that emits ``SESSION_NEEDS_ATTENTION`` and stamps the
terminal status/disposition. The call-site wiring -- which gate runs first at
which of the three park-decision sites -- lives in ``dispatch/routing.py``, not
here; this module owns the gates themselves, not the routing table.

Seven gates, in the order ``routing.py`` evaluates them:

  1. ``_should_gate_for_empty_diff`` (#1870) -- the branch has zero commits
     ahead of ``origin/<default_branch>``; nothing exists to review or ship.
  2. ``_should_gate_for_branch_staleness`` (#1823, #2979) -- merging
     ``origin/<default_branch>`` into the branch would conflict (a branch that
     is merely behind does not gate), per a probe precomputed outside the lock.
  3. ``_should_gate_for_review_staleness`` (#2123) -- the sentinel reports a
     ``review`` block whose ``reviewed_sha`` is missing, malformed, or does not
     match the worktree's live HEAD; the reviewers vouched for a different tree.
     A clean-mode HEAD past ``reviewed_sha`` by tolerated default-branch merges
     only, derived by cw from the worktree ledger and git, does not gate
     (#2861).
  4. ``_should_gate_for_review_health`` (#1702, extended by #1870) -- the review
     self-reported ``EXIT_FOR_HUMAN_REVIEW``, or no reviewer agent ran at all.
  5. ``_should_gate_for_scope_hint`` (#1617) -- an operator/queue
     ``scope_hint`` of ``"large"``.
  6. ``_should_force_hold_finalize`` (RFC 0011 A3, #1160) -- a proactive
     operator stop before an unattended finalize.
  7. ``_should_gate_for_signoff`` (RFC 0007 Phase 3, #990) -- an explicit
     operator signature slot.

Extracted from ``dispatch/routing.py`` by #1823 (it was 1482 lines, ~48% over
CLAUDE.md's ~1000-line ceiling; a fuller split remains #1728's job). Every name
here is re-exported through ``dispatch/__init__.py``'s existing facade, exactly
as ``routing.py``'s own surface is, so no ``from cw.dispatch import X`` call
site changed.

**Deferred-import discipline.** ``routing.py`` imports this module at module
top. Two gates need state that stays in ``routing.py``
(``_resolve_scope_tier``, ``_APPROVAL_GATE_REASON``) and reach back for it via
*function-level* imports. Promoting either to a module-top import recreates a
genuine circular import and ``cw.dispatch`` stops importing at all. This is the
same shape ``gating/``/``claim/`` have carried since #1310, guarded by the
same test (``test_dispatch_package_submodules_import_without_cycle``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from cw.auto_dev_result import SCOPE_TIER_LARGE
from cw.branch_ahead import commits_ahead_of_default, current_head_sha
from cw.config import load_effective_config
from cw.dev_queue import (
    BRANCH_STALENESS_GATE_DISPOSITION,
    EMPTY_DIFF_GATE_DISPOSITION,
    FINALIZE_GATE_HELD_DISPOSITION,
    REVIEW_HEALTH_GATE_DISPOSITION,
    REVIEW_STALENESS_GATE_DISPOSITION,
    SIGNOFF_GATE_DISPOSITION,
    transition_task_status,
)
from cw.dispatch.branch_freshness import has_conflicting_branch
from cw.dispatch.review_tip_verdicts import (
    TipCheck,
    TipKey,
    installed_tip_verdict,
)
from cw.events import record_event
from cw.models import (
    OrchestratorEventType,
    QueueItemStatus,
    resolve_base_branch,
)
from cw.queue_rows import resolve_hold_finalize
from cw.review_convergence import review_move_tolerance, tolerates_review_move
from cw.worktree import resolve_task_worktree

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import (
        ClientConfig,
        OrchestratorConfig,
        TicketTask,
    )


# paused_status written to SESSION_NEEDS_ATTENTION when the RFC 0011 A3
# proactive finalize hold parks a ticket at the REVIEW->FINALIZE checkpoint.
# Deliberately distinct from dev_queue.dispositions.FINALIZE_GATE_HELD_DISPOSITION
# ("finalize_gate_held") -- that constant classifies TicketTask.disposition,
# this one is a paused_status string. Different namespaces, same event. Follows
# the _APPROVAL_GATE_REASON / _UNKNOWN_CLIENT_REASON convention in routing.py.
# See GitHub #1160.
_FINALIZE_HOLD_REASON = "finalize_hold"


# paused_status written to SESSION_NEEDS_ATTENTION when the RFC 0007
# Phase 3 operator-signoff gate parks a ticket at the REVIEW->FINALIZE
# ship checkpoint (GitHub #990, #1552). Shares its literal string value
# with dev_queue.dispositions.SIGNOFF_GATE_DISPOSITION (task.disposition) by
# deliberate choice on that ticket -- unlike the _FINALIZE_HOLD_REASON /
# FINALIZE_GATE_HELD_DISPOSITION pair, which uses distinct strings across
# the two namespaces. See GitHub #1552.
_SIGNOFF_GATE_REASON = "signoff_gate"


# paused_status written to SESSION_NEEDS_ATTENTION when the #1702 review-health
# gate parks a REVIEW-stage ticket whose sentinel reported
# health.recommendation == "EXIT_FOR_HUMAN_REVIEW". Shares its literal string
# value with dev_queue.dispositions.REVIEW_HEALTH_GATE_DISPOSITION
# (task.disposition) by deliberate choice, following the _SIGNOFF_GATE_REASON /
# SIGNOFF_GATE_DISPOSITION precedent above rather than the _FINALIZE_HOLD_REASON
# / FINALIZE_GATE_HELD_DISPOSITION one -- still two constants in two namespaces,
# do not collapse them.
_REVIEW_HEALTH_GATE_REASON = "review_health_gate"


# paused_status written to SESSION_NEEDS_ATTENTION when the #1823 branch-
# staleness gate parks a REVIEW-stage ticket whose branch would conflict with
# origin/<default_branch> (#2979; the name predates that narrowing and is kept
# because rows, events and next_commands persist it). Shares its
# literal string value with dev_queue.dispositions.
# BRANCH_STALENESS_GATE_DISPOSITION (task.disposition) on the same
# _REVIEW_HEALTH_GATE_REASON precedent above -- still two constants in two
# namespaces, do not collapse them.
_BRANCH_STALENESS_REASON = "branch_behind_main"


# paused_status written to SESSION_NEEDS_ATTENTION when the #1870 empty-diff
# gate parks a REVIEW-stage ticket whose branch measures zero commits ahead of
# origin/<default_branch>. Shares its literal string value with
# dev_queue.dispositions.EMPTY_DIFF_GATE_DISPOSITION (task.disposition) on the
# _BRANCH_STALENESS_REASON precedent above -- still two constants in two
# namespaces, do not collapse them.
#
# Gate-suffixed, deliberately NOT the status-suffixed "empty_diff_blocked"
# Literal this gate backstops: that value is a STAGE_FAILURE_STATUSES member and
# therefore a BREADCRUMB_ELIGIBLE_PAUSED_STATUSES member by derivation, while
# every gate-class park here hardcodes breadcrumbs="" and must stay excluded
# from that set (#1729). One literal for both would put the two in conflict.
_EMPTY_DIFF_GATE_REASON = "empty_diff_gate"


# paused_status written to SESSION_NEEDS_ATTENTION when the #2123 review-
# staleness gate parks a REVIEW-stage ticket whose sentinel does not carry a
# review.reviewed_sha matching the worktree's live HEAD. Shares its literal
# string value with dev_queue.dispositions.REVIEW_STALENESS_GATE_DISPOSITION
# (task.disposition) on the _EMPTY_DIFF_GATE_REASON precedent above -- still two
# constants in two namespaces, do not collapse them.
_REVIEW_STALENESS_REASON = "review_artifacts_stale"


# The single Health.recommendation value that means "the producer does not
# vouch for this work". Pinned as a constant rather than an inline literal
# because it is compared against a raw sentinel dict (post-model_dump), where
# the schema's Literal type gives no compile-time protection against a typo.
# See cw.auto_dev_result.schema.Health.recommendation.
_DEGRADED_HEALTH_RECOMMENDATION = "EXIT_FOR_HUMAN_REVIEW"


def _resolve_health_recommendation(last_result: dict[str, object] | None) -> str | None:
    """Pull ``health.recommendation`` off a raw sentinel dict (#1702).

    Same defensive isinstance-guard shape as ``routing._extract_scope_tier``: a
    missing, null, or non-dict ``health`` block resolves to ``None`` rather
    than raising. ``health`` is required by the ``AutoDevResult`` schema, so a
    schema-valid sentinel always carries it -- but this function is also
    reachable from paths that never validated (Rule 6's non-dict fallback
    parks ``abandoned`` before either gated function runs, so it cannot reach
    here today; the guard is belt-and-suspenders against a future caller).
    """
    health_val = last_result.get("health") if last_result is not None else None
    if not isinstance(health_val, dict):
        return None
    recommendation = health_val.get("recommendation")
    return recommendation if isinstance(recommendation, str) else None


def _resolve_review_agents_run(last_result: dict[str, object] | None) -> int | None:
    """Pull ``review.agents_run`` off a raw sentinel dict (#1870).

    Same defensive isinstance-guard shape as
    :func:`_resolve_health_recommendation`, with one deliberate asymmetry: a
    *present* ``review`` block with no ``agents_run`` key resolves to ``0``, not
    ``None``. That is the schema's own default for the field (``Review.
    agents_run``, added at v5), so a pre-v5 payload genuinely means "no reviewer
    participation was reported" and the conservative reading is to park.

    An absent or non-dict ``review`` block, by contrast, resolves to ``None`` --
    "unmeasurable". That case is not a pre-v5 producer; it is a hand-built or
    partial routing dict that never carried review data at all, and treating it
    as zero would park every pre-existing dispatch path that routes on status
    alone.
    """
    review_val = last_result.get("review") if last_result is not None else None
    if not isinstance(review_val, dict):
        return None
    agents_run = review_val.get("agents_run", 0)
    # bool is an int subclass; exclude it so a stray `true` is not read as 1.
    if isinstance(agents_run, bool) or not isinstance(agents_run, int):
        return None
    return agents_run


def _reports_review_content(last_result: dict[str, object] | None) -> bool:
    """True iff *last_result* carries a ``review`` block at all (#2123).

    The scoping half of the staleness gate, split from the sha lookup because
    the two answer different questions and the gate treats them oppositely.
    This asks "did a producer report review content here?";
    :func:`_resolve_review_reviewed_sha` asks "and does that content say which
    tree it covered?".

    Exactly the distinction :func:`_resolve_review_agents_run` already draws
    and documents: an absent or non-dict ``review`` block is not a producer
    that under-reported, it is "a hand-built or partial routing dict that never
    carried review data at all". Several REVIEW-stage routing paths route on
    ``status`` alone and legitimately pass ``last_result=None``.
    """
    review_val = last_result.get("review") if last_result is not None else None
    return isinstance(review_val, dict)


def _resolve_review_reviewed_sha(last_result: dict[str, object] | None) -> str | None:
    """Pull ``review.reviewed_sha`` off a raw sentinel dict (#2123).

    Same defensive isinstance-guard shape as its two siblings above. Returns
    ``None`` for an absent ``review`` block, a missing key, and a non-string
    value alike -- unlike :func:`_resolve_review_agents_run` there is no schema
    default worth distinguishing, because the field has no meaningful zero.
    Callers pair this with :func:`_reports_review_content` to tell "no review
    block at all" apart from "a review block that did not say which tree it
    covered"; the gate treats those two oppositely.
    """
    review_val = last_result.get("review") if last_result is not None else None
    if not isinstance(review_val, dict):
        return None
    reviewed_sha = review_val.get("reviewed_sha")
    return reviewed_sha if isinstance(reviewed_sha, str) else None


def _should_gate_for_review_staleness(
    task: TicketTask,
    last_result: dict[str, object] | None,
    clients: dict[str, ClientConfig],
) -> bool:
    """True iff *task*'s reported review does not cover its current HEAD (#2123).

    The incident: a REVIEW-stage park released via ``cw dev-queue requeue``
    re-dispatches and can land back on ``review_pending_approval`` carrying the
    *earlier* pass's review block. Every field the approval path and the
    ``auto_approve_clean_review`` recipe check reads clean in that state --
    because those numbers are true, about a tree that is no longer what would
    ship. Nothing downstream compared the reviewed sha to the branch tip,
    because until this ticket the sentinel carried no sha to compare.

    **Scoped to sentinels that report review content, then fails CLOSED within
    that scope.** A payload with no ``review`` block does not gate -- see
    :func:`_reports_review_content`; it is the same carve-out
    ``_resolve_review_agents_run`` already documents, and without it every
    REVIEW-stage path that routes on ``status`` alone (signoff, force-hold,
    scope_hint, the stage-pointer walk, all of which legitimately pass
    ``last_result=None``) would park on this gate.

    Once a ``review`` block IS present, every unresolvable branch gates: a
    missing ``reviewed_sha``, a non-string one, and an unmeasurable worktree
    (``current_head_sha`` returns ``None``). That is the deliberate opposite
    polarity to ``_should_gate_for_branch_staleness``/
    ``_should_gate_for_empty_diff``, which fail open on their own unmeasurable
    case: those ask "is there evidence of a problem?", where absent evidence
    means none was found, while this asks "is there evidence this review is
    current?", where absent evidence means the review is not shown to be
    current, which is the problem itself. So a producer that reports a review
    but forgets the stamp parks loudly instead of silently bypassing the gate.
    Tickets in flight whose artifacts predate the field park once for a human
    look; that cost is accepted and bounded.

    Timing-agnostic by construction: it compares two strings and cannot tell
    *why* they match. The producers own the capture contract -- every executor
    stamps the sha AFTER its fix loop converges and its fix claims are verified
    (docs/headless-contract.md Note A14), so a match means the reviewed tree is
    the shippable tree. A pre-fix capture would mismatch HEAD on every round
    that fixed anything, which is why that contract, not this predicate, is
    where the timing lives.

    Callers MUST scope this to ``task.stage == Stage.REVIEW``, mirroring all
    six sibling gates: an IMPL-stage sentinel can legitimately carry a review
    block from an earlier pass, so a stage-agnostic version would park tickets
    mid-pipeline on a sha that is not meant to match yet.

    **Takes ``clients`` because ``task.worktree_path`` is never stamped on a
    dispatch-driven row** -- dispatch stamps the worktree on the ``Session``.
    Reading that field directly handed ``current_head_sha`` a ``None`` and, on
    a gate that fails closed, parked *every* daemon-dispatched REVIEW ticket
    carrying a review block. Resolution goes through
    :func:`cw.worktree.resolve_task_worktree`, the same helper
    ``dev_queue.lifecycle._local_plan_path`` uses, so the branch-derived
    fallback cannot drift between the two. An unresolvable worktree gates,
    exactly as an unmeasurable HEAD does: still no evidence the review is
    current. Note this is the opposite polarity to the two git-measured gates'
    unresolvable-client handling, which fail open -- see the paragraph above.

    **A tolerated default-branch merge does not gate (#2861).** A clean-mode
    ledger stays converged across a merge of ``origin/<default>`` that git
    itself would have written (the ``verify-tip`` rule, #2979), so its
    sentinel ships the older clean sha as ``reviewed_sha`` while HEAD is the
    merge. When the two
    differ, :func:`~cw.review_convergence.tolerates_review_move` decides. It
    is derived by cw at gate time from the worktree ledger
    (``.cw/review-convergence.json``), the worktree's git state and the live
    client config, never read from the sentinel, and it fails closed: no
    client, a blocking-mode client, the strict opt-out
    (``review.default_merge_tolerance: false``), an unreadable or unconverged
    ledger, a ``last_clean_sha`` that is not ``reviewed_sha``, unreadable git
    or any non-tolerated move (a conflict resolution or a hand edit, until
    ``cw review converge delta-confirm`` records a ``delta`` round over it,
    #2980) all gate.
    The rule is the same for every loop backend. The ledger and the worktree git state
    are worker-reachable: they are the same evidence ``verify-tip`` already
    trusts, so this is not tamper-proof, and it is not a regression.

    The pass adds ZERO log or audit emission for a pass or a gate decision. The
    sweep's deferral line and the verdict-miss warning are not gate pass/fail.
    The gate is a pure predicate that routing evaluates per consumed completion
    event for a REVIEW row (via ``apply_staged_decision`` in
    ``dispatch/loop.py``, under ``dev_queue_lock``) and at the scope-gated router
    sites in ``routing``, whose Stop-hook, ``cw spawn`` and reconcile callers hold
    ``sessions_lock``: the tip git there is a ticketed ADR-0019 exception. A
    tolerated pass is as silent as ``reviewed_sha == HEAD``. The decision is
    reproducible from the ledger plus git, and the ``default_merge_tolerated``
    key on the ``converge init`` / ``status`` / ``verify-tip`` / ``finalize``
    JSON is the only signal. The gate does not fetch ``origin/<default>``: a
    stale local tracking ref makes the predicate refuse and the gate park
    (strict), where the fetching ``verify-tip`` may accept; that is the
    fail-closed direction.

    The predicate's tip git runs before ``dev_queue_lock``, in
    ``review_tip_sweep`` (#2994, ADR-0022 invariant 3), for a row whose
    ``reviewed_sha`` is not HEAD and whose client and ledger already qualify.
    That sweep bounds the tip checks per tick, not the gate's other reads: the
    locked gate still plans every row it evaluates (file reads of HEAD and, for
    an unstamped row, the branch, plus the ledger; git only in a reftable
    repository). It applies a verdict only on an exact key match; on a miss under an
    active scope, or with no scope installed (a single-row caller, or an
    unreadable sweep), it runs the tip check inline and uncapped, and a miss
    under a scope logs a WARNING (the normal path has none).
    """
    plan = plan_review_staleness(task, last_result, clients)
    if isinstance(plan, bool):
        return plan
    tolerated = installed_tip_verdict(plan.key)
    if tolerated is None:
        tolerated = tolerates_review_move(
            plan.client,
            plan.worktree,
            reviewed_sha=plan.key.reviewed_sha,
            head_sha=plan.key.head_sha,
            task=task,
        )
    return not tolerated


def _measure_review(
    task: TicketTask,
    last_result: dict[str, object] | None,
    clients: dict[str, ClientConfig],
) -> tuple[str, str, ClientConfig | None, Path] | None:
    """``(reviewed_sha, head_sha, client, worktree)``, or ``None`` if unmeasurable.

    ``None`` is the gate's fail-closed case: a missing ``reviewed_sha``, an
    unresolvable worktree, or an unmeasurable HEAD (#2123).
    """
    reviewed_sha = _resolve_review_reviewed_sha(last_result)
    if reviewed_sha is None:
        return None
    client = clients.get(task.client)
    worktree_path = resolve_task_worktree(task, client)
    if worktree_path is None:
        return None
    head_sha = current_head_sha(worktree_path)
    if head_sha is None:
        return None
    return reviewed_sha, head_sha, client, worktree_path


def plan_review_staleness(
    task: TicketTask,
    last_result: dict[str, object] | None,
    clients: dict[str, ClientConfig],
) -> bool | TipCheck:
    """Plan the REVIEW staleness decision, without the tip git (#2994).

    Returns the final gate answer (``True`` gates) when no git check is needed,
    or a :class:`TipCheck` when the only open question is
    :func:`~cw.review_convergence.tolerates_review_move`. The pre-lock sweep
    (``review_tip_sweep``) runs that check for a :class:`TipCheck`; the in-lock
    gate then reads the verdict. ``review_move_tolerance`` is the git-free
    precheck, and it is ``None`` exactly when ``tolerates_review_move`` must
    answer False (no client, blocking mode, opt-out, or unconverged ledger).
    """
    if not _reports_review_content(last_result):
        return False
    measured = _measure_review(task, last_result, clients)
    if measured is None:
        return True
    reviewed_sha, head_sha, client, worktree_path = measured
    if reviewed_sha == head_sha:
        return False
    if client is None or (
        review_move_tolerance(
            client, worktree_path, reviewed_sha=reviewed_sha, task=task
        )
        is None
    ):
        return True
    return TipCheck(
        key=TipKey(task.client, task.ticket_id, reviewed_sha, head_sha),
        client=client,
        worktree=worktree_path,
        task=task,
    )


def _should_gate_for_review_health(last_result: dict[str, object] | None) -> bool:
    """True iff *last_result* reports degraded review health (#1702).

    ``_derive_health`` (codex review) computes an accurate
    ``Health.recommendation`` from real reviewer participation, but before
    #1702 nothing downstream read it -- ``_route_stage_success`` and
    ``_route_scope_gated_approval`` advanced purely off ``status``, so a review
    that self-reported "I could not vouch for this" still shipped unattended.

    Callers MUST scope this to ``task.stage == Stage.REVIEW``. It is
    deliberately NOT stage-agnostic: the removed local executor's
    ``synthesize_git_result`` (#3995) hardcoded ``EXIT_FOR_HUMAN_REVIEW`` on its
    only success path (#1580) as an honest "I have no reviewer, so I cannot
    claim this is vetted" default, not a derived review signal. Gating on that
    at IMPL stage would misread the default as a real degraded-review verdict
    and permanently park every former LOCAL-backend IMPL completion, silently
    disabling the documented unattended
    ``IMPL -> REVIEW`` auto-advance (config/CONFIG_REFERENCE.md).

    Anything other than the degraded literal -- ``"PROCEED"``, a missing or
    malformed ``health`` block, a non-str value -- is "not degraded", so this
    is a pure boolean gate with no effect on any pre-existing routing path.

    **Second disjunct (#1870): ``review.agents_run == 0``.** A review pass that
    ran zero reviewer agents has not reviewed anything, whatever its
    ``recommendation`` says -- and the incident this ticket closes rode exactly
    that shape (``PROCEED`` + ``agents_run: 0``) past this gate to the Stage 4
    approval prompt. ``gate_recipes.auto_approve_clean_review`` (#1194, contract
    Note A9) already treated ``agents_run > 0`` as part of a clean review, but
    that recipe was opt-in and default-OFF at the time; this *mandatory* gate
    had no such check. Sharing ``review_health_gate``'s disposition/paused_status
    deliberately: both mean "the review did not vouch for this", which is one
    operator-facing class, not two.

    Safe precisely because this function is call-site-scoped to
    ``Stage.REVIEW``. At any earlier stage a sentinel legitimately reports zero
    reviewer agents (none has run yet), so a stage-agnostic version of this
    disjunct would park every IMPL completion in the pipeline.
    """
    recommendation = _resolve_health_recommendation(last_result)
    return (
        recommendation == _DEGRADED_HEALTH_RECOMMENDATION
        or _resolve_review_agents_run(last_result) == 0
    )


def _should_gate_for_scope_hint(
    task: TicketTask, last_result: dict[str, object] | None
) -> bool:
    """True iff the resolved scope tier requires parking at the REVIEW boundary
    (#1617).

    Mirrors ``_should_gate_for_signoff``/``_should_force_hold_finalize``'s
    two-arg predicate shape so all three REVIEW-scoped gate checks read
    identically at each call site. Deliberately checks for exactly
    ``SCOPE_TIER_LARGE``, NOT Rule 1's conservative "not small" semantics
    (``_resolve_scope_tier(...) != SCOPE_TIER_SMALL``, which also catches an
    unresolved/``None`` tier): ``STAGE_SUCCESS_STATUSES`` sentinels
    (``stage_complete``/``shipped``) routinely omit ``scope.tier`` entirely --
    it is only meaningful on a scope-gated-approval sentinel -- so treating
    "unknown" as "gate" here would park nearly every ordinary REVIEW->FINALIZE
    advance. Reuses ``_resolve_scope_tier`` so this predicate and Rule 1's
    escalate-only precedence never drift.
    """
    # Deferred, not module-top: _resolve_scope_tier stays in routing.py (it is
    # also called directly by _route_scope_gated_approval and
    # _record_scope_routing_decision), and routing.py imports this module at
    # module top. See this module's docstring on the #1310 precedent.
    from cw.dispatch.routing import _resolve_scope_tier

    return _resolve_scope_tier(last_result, task) == SCOPE_TIER_LARGE


def resolve_signoff(
    task: TicketTask,
    clients: dict[str, ClientConfig],
    config: OrchestratorConfig,
) -> Literal["operator"] | None:
    """Resolve the effective operator-signoff policy for *task* (RFC 0007 Phase 3).

    Precedence (highest to lowest), mirroring ``resolve_reap_policy``
    (reconcile/_shared/_reap.py) but with a 3rd tier for the per-ticket override:
      1. ``TicketTask.signoff`` -- per-ticket override (``cw dev-queue add
         --signoff operator``).
      2. ``LaneConfig.signoff`` in the task's client config.
      3. ``OrchestratorConfig.default_signoff`` -- global default; ``"none"``
         resolves to ``None`` (no gate).

    A task whose client is absent from *clients*, or whose lane name is not
    declared in that client's lanes, falls through to the global default --
    keeps behaviour identical to the pre-#990 read for any task that predates
    lane stamping. See GitHub #990.
    """
    if task.signoff is not None:
        return task.signoff
    client_cfg = clients.get(task.client)
    if client_cfg is not None:
        for lane_cfg in client_cfg.effective_lanes:
            if lane_cfg.name == task.lane and lane_cfg.signoff is not None:
                return lane_cfg.signoff
    return config.default_signoff if config.default_signoff != "none" else None


def _should_gate_for_signoff(
    task: TicketTask, clients: dict[str, ClientConfig]
) -> bool:
    """True iff *task* requires an explicit operator signoff before advancing.

    Lazily loads ``OrchestratorConfig`` itself -- the single call site for that
    load -- so ``_route_staged_decision``/``apply_staged_decision`` (and
    ``approve_ticket`` in dev_queue.py, its other caller) keep their existing
    signatures unchanged (#990). Mirrors the ad hoc ``load_effective_config()``
    calls already made elsewhere in ``run_dispatch_loop``.
    """
    config = load_effective_config()
    return resolve_signoff(task, clients, config) is not None


def _gate_recipe_will_release(
    task: TicketTask,
    last_result: dict[str, object] | None,
    clients: dict[str, ClientConfig],
) -> bool:
    """True iff a gate recipe will release *task*'s Large approval park.

    Rule 1 still parks the row BLOCKED_ON_USER (the recipes act on parked
    rows), but skips the SESSION_NEEDS_ATTENTION page when this holds: the
    next reconcile tick clears the gate with no one involved, so paging the
    operator for it is noise. Lazily loads ``OrchestratorConfig`` exactly as
    :func:`_should_gate_for_signoff` does, and defers the
    ``cw.reconcile.gate_recipes`` import because that module imports
    ``cw.dev_queue``, which reaches back into this package.
    """
    from cw.reconcile.gate_recipes import gate_recipe_will_release

    return gate_recipe_will_release(task, last_result, clients, load_effective_config())


def _should_force_hold_finalize(
    task: TicketTask, clients: dict[str, ClientConfig]
) -> bool:
    """True iff *task* must stop before an unattended finalize (RFC 0011 A3).

    Lazily loads ``OrchestratorConfig`` itself -- the single call site for that
    load -- so the three REVIEW-scoped gate sites and ``_approve_ticket_locked``
    keep their existing signatures unchanged. Exact sibling of
    ``_should_gate_for_signoff`` above, including the two-arg shape. See GitHub
    #1160.
    """
    config = load_effective_config()
    return resolve_hold_finalize(task, clients, config) is not None


def _should_gate_for_branch_staleness(
    task: TicketTask, clients: dict[str, ClientConfig]
) -> bool:
    """True iff merging ``origin/<default_branch>`` into *task*'s branch would conflict.

    #1823 parked a branch behind main with overlapping files; #2979 narrows
    that to a probe-reported conflict: a branch that is merely behind, or whose
    merge would be textually clean, is NOT gated (ADR-0022). The probe runs
    outside ``dev_queue_lock`` (``branch_freshness.resolve_conflicting_branches``
    before ``consume_completed_sessions`` takes the lock); this predicate only
    reads its verdict through ``branch_freshness.has_conflicting_branch``, so it
    does no I/O and fails open wherever no verdict was installed.

    Callers MUST scope this to ``task.stage in BRANCH_CONFLICT_GATED_STAGES``
    (IMPL and REVIEW). #1823 scoped it to REVIEW so a branch that merely
    drifted mid-IMPL could finish and be re-reviewed; since #2979 the predicate
    fires only on a conflict, which IMPL must resolve before it reports
    complete, so #4145 gates the IMPL completion too (ADR-0022 amendment). The
    other REVIEW gates stay REVIEW-scoped.

    Fails open on an unresolvable client -- without a ``ClientConfig`` there is
    no authoritative ``default_branch``, and guessing ``"main"`` would park
    rows on any client that does not use it. Two-arg predicate shape matching
    ``_should_gate_for_signoff``/``_should_force_hold_finalize`` so every gate
    check reads identically at each call site.
    """
    if clients.get(task.client) is None:
        return False
    return has_conflicting_branch(task.client, task.ticket_id)


def _should_gate_for_empty_diff(
    task: TicketTask, clients: dict[str, ClientConfig]
) -> bool:
    """True iff *task*'s branch carries no commits at all (#1870).

    The narrowest possible claim: ``origin/<base>..HEAD`` measures exactly
    zero, where ``<base>`` is the row's merge target (``resolve_base_branch``,
    #3780; ``default_branch`` for a null base). Not "small", not "suspicious"
    -- empty. A branch in that state has nothing for a reviewer to have
    reviewed and nothing for a PR to carry, so letting it reach the Stage 4
    approval prompt asks an operator to approve an empty diff dressed as an
    ordinary scope-tier decision, which is the incident this gate closes.

    Git-measured, deliberately independent of anything the producer self-reports
    -- the observed branch reached REVIEW *through* IMPL's own empty-diff gate
    (auto-dev-impl.md Step 2.5), via a stage-pointer walk / resume path that
    advanced ``task.stage`` without re-running it against the final branch
    state. Only a check dispatch performs itself can catch that class.

    Callers MUST scope this to ``task.stage == Stage.REVIEW``, mirroring all
    five sibling gates: an IMPL-stage task may legitimately have nothing pushed
    yet, and gating there would park work that is simply not finished.

    Fails open twice over -- on an unresolvable client (no ``ClientConfig``
    means no authoritative ``default_branch``, and guessing ``"main"`` would
    park rows on any client that does not use it, exactly as
    ``_should_gate_for_branch_staleness`` reasons) and on an unmeasurable
    worktree (``commits_ahead_of_default`` returns ``None``, never ``0``).
    """
    client_cfg = clients.get(task.client)
    if client_cfg is None:
        return False
    base = resolve_base_branch(client_cfg, task)
    return commits_ahead_of_default(task.worktree_path, base) == 0


def _park_finalize_hold(task: TicketTask) -> None:
    """Park *task* BLOCKED_ON_USER for an A3 force-hold (RFC 0011 A3, #1160).

    Shared by all three REVIEW-scoped gate sites in ``routing.py`` so neither
    the attention payload nor the status/disposition pairing can drift between
    them; the surrounding control flow (``return "parked"`` vs falling through
    an ``if``/``elif``/``else``) stays at each call site because it differs per
    site.
    """
    record_event(
        OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        {
            "session_id": task.session_id or "",
            "session_name": "",
            "client": task.client,
            "ticket_id": task.ticket_id,
            "claude_session_id": None,
            "paused_status": _FINALIZE_HOLD_REASON,
            "breadcrumbs": "",
            "crashed": False,
            "lane": task.lane,
        },
        correlation_id=task.ticket_id,
    )
    transition_task_status(
        task,
        QueueItemStatus.BLOCKED_ON_USER,
        disposition=FINALIZE_GATE_HELD_DISPOSITION,
    )


def _park_signoff_gate(task: TicketTask) -> None:
    """Park *task* AWAITING_OPERATOR_SIGNOFF for the RFC 0007 Phase 3 ship
    checkpoint (REVIEW->FINALIZE, #990, #1552).

    Shared by all four signoff-park sites -- three in ``routing.py``'s staged
    -decision routing table, plus dev_queue.approval's `approve` CLI path
    -- so neither the attention payload nor the status/disposition pairing
    can drift between them (mirrors _park_finalize_hold above). Before
    #1552 none of the four sites emitted SESSION_NEEDS_ATTENTION at park
    time; the gap was only latency, not permanent silence -- the durable
    escalation sweep (cw.reconcile.escalation) still fires OPERATOR_
    ESCALATION once, ESCALATION_PARK_MINUTES later, for any park this
    helper does not reach (e.g. one already parked before this shipped).
    """
    # Why: emits before transition_task_status, matching _park_finalize_hold's
    # existing order above -- a #1552 review pass flagged the resulting crash
    # window (event durably logged before the caller's save_dev_queue()
    # persists the status change) but this ordering is an established,
    # unchanged pattern across every _park_* helper in this module, not new
    # risk introduced here; diverging just for this one helper would break
    # the field-for-field mirroring that ticket was explicitly scoped to do.
    record_event(
        OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        {
            "session_id": task.session_id or "",
            "session_name": "",
            "client": task.client,
            "ticket_id": task.ticket_id,
            "claude_session_id": None,
            "paused_status": _SIGNOFF_GATE_REASON,
            "breadcrumbs": "",
            "crashed": False,
            "lane": task.lane,
        },
        correlation_id=task.ticket_id,
    )
    transition_task_status(
        task,
        QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        disposition=SIGNOFF_GATE_DISPOSITION,
    )


def _park_scope_hint_gate(task: TicketTask) -> None:
    """Park *task* BLOCKED_ON_USER for a ``scope_hint=="large"`` escalation at
    the REVIEW->FINALIZE boundary (#1617).

    Shared by ``_route_stage_success`` and ``_walk_stage_pointer_forward`` --
    the two REVIEW-scoped park-decision sites that (unlike
    ``_route_scope_gated_approval``, Rule 1) do not naturally carry a
    status-derived disposition to stamp, since their incoming sentinel status
    (``stage_complete``/``shipped``) is not itself an approval-gated status.
    Reuses ``_APPROVAL_GATE_REASON`` as both the ``SESSION_NEEDS_ATTENTION``
    ``paused_status`` and the task ``disposition``, mirroring
    ``_park_finalize_hold``/``_park_signoff_gate``'s fixed-disposition-constant
    shape. Deliberately NOT used by ``_route_scope_gated_approval`` itself:
    that site's existing disposition is the incoming sentinel status (e.g.
    ``"review_pending_approval"``), an established, test-covered behavior.
    """
    # Deferred, not module-top: _APPROVAL_GATE_REASON stays in routing.py (it
    # is also used directly by _route_scope_gated_approval's own non-small-tier
    # park), and routing.py imports this module at module top. See this
    # module's docstring on the #1310 precedent.
    from cw.dispatch.routing import _APPROVAL_GATE_REASON

    record_event(
        OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        {
            "session_id": task.session_id or "",
            "session_name": "",
            "client": task.client,
            "ticket_id": task.ticket_id,
            "claude_session_id": None,
            "paused_status": _APPROVAL_GATE_REASON,
            "breadcrumbs": "",
            "crashed": False,
            "lane": task.lane,
        },
        correlation_id=task.ticket_id,
    )
    transition_task_status(
        task, QueueItemStatus.BLOCKED_ON_USER, disposition=_APPROVAL_GATE_REASON
    )


def _park_review_health_gate(task: TicketTask) -> None:
    """Park *task* BLOCKED_ON_USER for degraded review health (#1702).

    Shared by ``_route_stage_success`` (Rule 3) and
    ``_route_scope_gated_approval`` (Rule 1) so neither the attention payload
    nor the status/disposition pairing can drift between the two sites.
    Field-for-field mirror of ``_park_scope_hint_gate`` above, including its
    emit-before-transition ordering (see ``_park_signoff_gate``'s note on why
    that ordering is kept uniform across every ``_park_*`` helper here).

    BLOCKED_ON_USER, not AWAITING_OPERATOR_SIGNOFF: the signoff status means
    "waiting for an operator to authorize a shippable result", and this result
    is not yet shippable -- there is nothing to authorize until review is
    re-run. Accordingly ``cw dev-queue approve`` fails closed on a row parked
    this way (``approval.py``'s gate-release condition matches neither the
    scope-gated statuses nor the approval-gate disposition); the intended
    recovery is ``cw dev-queue requeue``/``drain``.

    ``breadcrumbs`` is hardcoded ``""`` here, deliberately (#1729) -- see the
    module-level comment above
    ``routing.stage_failure.BREADCRUMB_ELIGIBLE_PAUSED_STATUSES``.
    #1775 reaffirms that choice specifically for a degraded reviewer's stated
    reason: it has no data path into this function's scope (``task`` only,
    no ``ReviewVerdict`` in hand) and does not need one. On the
    ``block_reason is not None`` branches (MUST_FIX findings,
    mechanically-rejected, discarded findings), ``render_verdict_comment``
    has indeed already posted the reviewer's rationale to the ticket by the
    time this park runs. But the plain stage_complete/degraded-health path
    this function actually gates -- a clean-but-degraded pass with no
    MUST_FIX finding -- never calls ``render_verdict_comment`` (#2094
    forensics trace), so nothing was posted to the ticket on that path; the
    per-reviewer rationale instead reaches the operator via the sentinel's
    ``friction_highlights``/``health.agent_health_summary`` and the on-disk
    diagnostics bundle (see ``docs/events.md``'s ``review_health_gate``
    entry) -- mirroring how ``routing.stage_failure.
    _park_must_fix_mechanically_rejected`` documents its own deliberate
    divergence from this same convention.
    """
    record_event(
        OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        {
            "session_id": task.session_id or "",
            "session_name": "",
            "client": task.client,
            "ticket_id": task.ticket_id,
            "claude_session_id": None,
            "paused_status": _REVIEW_HEALTH_GATE_REASON,
            "breadcrumbs": "",
            "crashed": False,
            "lane": task.lane,
        },
        correlation_id=task.ticket_id,
    )
    transition_task_status(
        task,
        QueueItemStatus.BLOCKED_ON_USER,
        disposition=REVIEW_HEALTH_GATE_DISPOSITION,
    )


def _park_branch_staleness_gate(task: TicketTask) -> None:
    """Park *task* BLOCKED_ON_USER for a conflicting ticket branch (#1823).

    Shared by the three park-decision sites in ``routing.py``; two of them
    (the staged advance and the stage walk) also park an IMPL row (#4145), at
    stage IMPL, whose release is IMPL-specific (``park_guidance``).
    Field-for-field mirror of ``_park_review_health_gate`` above, including its
    emit-before-transition ordering.

    BLOCKED_ON_USER with a disposition distinct from the incoming sentinel
    status is the load-bearing part of this gate. Both release paths key off
    something the staleness check never touches -- ``cw dev-queue approve``
    reads ``session.last_result.status`` (still ``review_pending_approval``
    here) and the RFC 0009 ``auto_approve_clean_review`` recipe reads the same
    sentinel's five clean-review fields -- so without a divergent
    ``task.disposition`` for those two to exclude on, a staleness park would be
    released by either one and ship the stale tree anyway. See
    ``dev_queue.gates._not_at_approval_gate`` and
    ``reconcile.gate_recipes._detect_auto_approve_review``.

    ``breadcrumbs`` is hardcoded ``""``, following the same #1729 convention
    every gate-class park here uses; the recovery is ``cw dev-queue
    requeue``/``drain`` after rebasing the branch.
    """
    record_event(
        OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        {
            "session_id": task.session_id or "",
            "session_name": "",
            "client": task.client,
            "ticket_id": task.ticket_id,
            "claude_session_id": None,
            "paused_status": _BRANCH_STALENESS_REASON,
            "breadcrumbs": "",
            "crashed": False,
            "lane": task.lane,
        },
        correlation_id=task.ticket_id,
    )
    transition_task_status(
        task,
        QueueItemStatus.BLOCKED_ON_USER,
        disposition=BRANCH_STALENESS_GATE_DISPOSITION,
    )


def _park_empty_diff_gate(task: TicketTask) -> None:
    """Park *task* BLOCKED_ON_USER for a branch with no commits (#1870).

    Shared by all three REVIEW-scoped park-decision sites in ``routing.py``.
    Field-for-field mirror of ``_park_branch_staleness_gate`` above, including
    its emit-before-transition ordering.

    The divergent ``task.disposition`` is load-bearing for the same reason it is
    on the staleness gate: both release paths key off something this check never
    touches -- ``cw dev-queue approve`` reads ``session.last_result.status``
    (still ``review_pending_approval`` here) and the RFC 0009
    ``auto_approve_clean_review`` recipe reads that same sentinel's clean-review
    fields -- so without a disposition for those two to exclude on, an empty
    branch would be released by either and ship nothing at all.

    ``breadcrumbs`` is hardcoded ``""``, following the same #1729 convention
    every gate-class park here uses; the recovery is to push real commits and
    ``cw dev-queue requeue``, or to close the ticket.
    """
    record_event(
        OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        {
            "session_id": task.session_id or "",
            "session_name": "",
            "client": task.client,
            "ticket_id": task.ticket_id,
            "claude_session_id": None,
            "paused_status": _EMPTY_DIFF_GATE_REASON,
            "breadcrumbs": "",
            "crashed": False,
            "lane": task.lane,
        },
        correlation_id=task.ticket_id,
    )
    transition_task_status(
        task,
        QueueItemStatus.BLOCKED_ON_USER,
        disposition=EMPTY_DIFF_GATE_DISPOSITION,
    )


def _park_review_staleness_gate(task: TicketTask) -> None:
    """Park *task* BLOCKED_ON_USER for review artifacts older than HEAD (#2123).

    Shared by the two REVIEW-scoped park-decision sites that wire this gate
    (``_route_stage_success`` and ``_route_scope_gated_approval``).
    Field-for-field mirror of ``_park_branch_staleness_gate`` above, including
    its emit-before-transition ordering.

    The divergent ``task.disposition`` is the load-bearing part, exactly as it
    is on the branch-staleness gate: both release paths key off something this
    check never touches -- ``cw dev-queue approve`` reads
    ``session.last_result.status`` (still ``review_pending_approval`` here) and
    the RFC 0009 ``auto_approve_clean_review`` recipe reads that same
    sentinel's five clean-review fields, every one of which reads clean because
    they describe the tree the reviewers *did* see. Without a disposition for
    those two to exclude on, either would release the row and ship a tree
    nobody reviewed. See ``dev_queue.gates._not_at_approval_gate`` and
    ``reconcile.gate_recipes._detect_auto_approve_review``.

    ``breadcrumbs`` is hardcoded ``""``, following the same #1729 convention
    every gate-class park here uses; the recovery is ``cw dev-queue
    requeue``/``drain``, which re-runs review against the current HEAD.
    """
    record_event(
        OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        {
            "session_id": task.session_id or "",
            "session_name": "",
            "client": task.client,
            "ticket_id": task.ticket_id,
            "claude_session_id": None,
            "paused_status": _REVIEW_STALENESS_REASON,
            "breadcrumbs": "",
            "crashed": False,
            "lane": task.lane,
        },
        correlation_id=task.ticket_id,
    )
    transition_task_status(
        task,
        QueueItemStatus.BLOCKED_ON_USER,
        disposition=REVIEW_STALENESS_GATE_DISPOSITION,
    )
