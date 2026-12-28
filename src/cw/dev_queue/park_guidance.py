"""Why a parked row sits where it does: the prose a refusal prepends (#2692).

Split from :mod:`cw.dev_queue.next_commands` (#2765), which owns the rule table
that selects commands. This module owns only the disposition -> guidance text
table and the ``resolve`` command the plan-stage entries name. Dispositions
without an entry fall through to the rule commands alone.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.auto_dev_result import REVIEW_OPERATOR_ACTIONABLE_BLOCKER_REASON
from cw.dev_queue.dispositions import (
    AWAITING_CI_EVIDENCE_DISPOSITION,
    AWAITING_OPERATOR_DISPOSITION,
    BRANCH_STALENESS_GATE_DISPOSITION,
    GATE_NOT_RUN_DISPOSITION,
    GATE_TIMEOUT_DISPOSITION,
    PLAN_COPY_WRITE_FAILED_DISPOSITION,
    REVIEW_CAPABILITY_RELANE_GENERIC,
    REVIEW_CAPABILITY_UNMET_DISPOSITION,
    REVIEW_ENGINE_UNSUPPORTED_DISPOSITION,
    REVIEW_HEALTH_GATE_DISPOSITION,
    REVIEW_STALENESS_GATE_DISPOSITION,
    STALE_DISPATCH_DISPOSITION,
    WORKTREE_SETUP_FAILED_DISPOSITION,
)
from cw.dev_queue.gates import (
    AMBIGUITIES_PENDING_RESOLUTION_STATUS,
    MERGE_GATE_BLOCKED_STATUS,
    PREMISES_PENDING_VERIFICATION_STATUS,
)
from cw.models import Stage
from cw.models.enums import DEPENDENCY_HOLD_DISPOSITION

if TYPE_CHECKING:
    from cw.models import TicketTask

RESOLVE_COMMAND = "cw dev-queue resolve --file <decisions.md>"

# Why a parked row with this disposition sits where it does, prepended to the
# refusal's commands. Dispositions without an entry fall through to the rule
# commands alone.
PARK_GUIDANCE: dict[str, str] = {
    # GitHub #2321: waits on the PR named by blocked_on_pr. The serve loop
    # releases it on merge; a PR that closes unmerged leaves it held and emits
    # a session.reap_proposed event.
    DEPENDENCY_HOLD_DISPOSITION: (
        "This ticket is held until its blocking PR merges. The serve loop"
        " releases it on merge by itself. If the PR closes unmerged the row"
        " stays held and a session.reap_proposed event names it. Release it now"
        " with `cw dev-queue requeue`. A declared merge prerequisite re-parks"
        " the row on requeue until that PR merges; remove it with"
        " `cw dev-queue prerequisite <ticket> -c <client> --pr <N> --remove`."
    ),
    AMBIGUITIES_PENDING_RESOLUTION_STATUS: (
        "The worker parked on open ambiguities. Answer them on the ticket, then"
        f" re-run the stage. At the plan stage, `{RESOLVE_COMMAND}` records"
        " the answers on the row and requeues it, with"
        " no tracker comment needed."
    ),
    PREMISES_PENDING_VERIFICATION_STATUS: (
        "The worker parked on unverified premises. Verify them and record the"
        " results on the ticket, then re-run the stage. At the plan stage,"
        f" `{RESOLVE_COMMAND}` records the verification"
        " results on the row and requeues it."
    ),
    REVIEW_ENGINE_UNSUPPORTED_DISPOSITION: (
        "The client sets review.engine, but this REVIEW lane cannot run it: an"
        " opencode or local lane never can, and a codex lane refuses a"
        " cw-engine.json that is invalid or does not declare codex. Fix the lane"
        " config (claude-native or codex), or repair cw-engine.json"
        " (`cw review engine validate --kind manifest`), then"
        " `cw dev-queue requeue`."
    ),
    REVIEW_CAPABILITY_UNMET_DISPOSITION: (
        "The REVIEW lane's runner does not declare every runtime capability the"
        " client's review.engine requires, so the row was refused before any"
        " worker started. Declare the missing capabilities on this lane's"
        " pipeline.executors.review.runtime_capabilities in clients.yaml, then"
        " `cw dev-queue requeue` releases it. " + REVIEW_CAPABILITY_RELANE_GENERIC
    ),
    WORKTREE_SETUP_FAILED_DISPOSITION: (
        "A worktree_setup command failed, so no worker started. See"
        " `.cw/worktree-setup.log` in the ticket's worktree, fix the command or"
        " environment, then `cw dev-queue requeue`."
    ),
    PLAN_COPY_WRITE_FAILED_DISPOSITION: (
        "cw could not write its copy of .cw/plan.md, so the ticket was not"
        " advanced past plan. The blocked reason names the path and the error."
        " Fix the cw state directory (space, ownership, permissions), then"
        " `cw dev-queue requeue`."
    ),
    GATE_TIMEOUT_DISPOSITION: (
        "The gate was cut off at the foreground ceiling, not failed;"
        " nothing was regressed to impl. On the reuse path the PR's auto-merge"
        " was left as found; on the create path no PR exists yet, so there is"
        " nothing to merge or to check. If the row has a PR, confirm required CI"
        " is green at the PR head. In the row's worktree (the sentinel's"
        " `worktree_path`), at the head named in the sentinel's `details`, run"
        " the timed-out gate by hand with no time limit. If it passes on a clean"
        " tree, run `prep_pr_state.py gate-pass record <gate>` there only for a"
        " gate `detect-gates` names (for a `Step 8 ship-it` gate record"
        " nothing: the requeue runs it again as a gate job with no time"
        " limit), then requeue the row with `cw dev-queue requeue`."
    ),
    GATE_NOT_RUN_DISPOSITION: (
        "A gate job was not run, so nothing passed or failed and nothing was"
        " regressed to impl. Either the job was lost or its calls errored three"
        " times, or, on a host without the job runner, a gate call was cut off"
        " before it returned. Read the sentinel's `details` and, in the row's"
        " worktree (the sentinel's `worktree_path`),"
        " `.cw/gate-jobs/*/output.log`, and fix what stopped the run (on a host"
        " without the runner, run `scripts/install-skills.sh`). cw signals and"
        " kills nothing: if a job there is still running and hung, check its"
        " process group with `pgrep -a -g <pgid>` (the pgid is on the"
        " CW_GATE_JOB_PENDING line and in the job's `process.json`), then stop"
        " it with `kill -TERM -- -<pgid>`. Then requeue the row with"
        " `cw dev-queue requeue`."
    ),
    AWAITING_CI_EVIDENCE_DISPOSITION: (
        "The finalize stage is waiting on CI, not failed. The PR exists and cw"
        " did not arm auto-merge: the repo's `quality_gates.ci_evidence` maps one"
        " or more gates to CI checks, those gates were not run locally, and cw"
        " could not show that arming was safe. A check required on the base"
        " branch with no bypass does not on its own park the row while it is"
        " pending, missing or green. For any other mapped check, claude finalize"
        " first waits up to 30 minutes for green at the PR head; codex finalize"
        " does not wait, and parks its create path even if the check is already"
        " green. Waiting or deferred: once"
        " the mapped checks have finished, release the row with"
        " `cw dev-queue requeue`. Red: the mapped check failed, which is a CI"
        " failure, not a gate failure; regress with"
        " `cw dev-queue requeue --stage impl --regress` (add"
        " `--review-feedback-file <file>` with head-pinned evidence of the"
        " failure). A mapped check that never reports (renamed or path-filtered)"
        " parks every requeue, because there is no timer fallback (ADR-0014):"
        " correct or remove its `quality_gates.ci_evidence` entry on the base"
        " branch (the map is read from the worktree's `origin/<base>` ref, so it"
        " must have fetched the change), or run the gate by hand and merge the"
        " PR yourself, then `cw dev-queue remove` the row. The worktree's"
        " arm-seam hold is released by the green requeue; to drop it by hand,"
        ' run `"$FINALIZE" ci-hold release --repo-path <worktree>` there.'
    ),
    REVIEW_HEALTH_GATE_DISPOSITION: (
        "Review health is degraded. This clears by re-running review, not by approving."
    ),
    REVIEW_STALENESS_GATE_DISPOSITION: (
        "The review artifacts predate the branch head. Re-running review clears"
        " it; approving does not."
    ),
    BRANCH_STALENESS_GATE_DISPOSITION: (
        "The branch conflicts with the default branch. Merge the default branch"
        " into it once and resolve the conflict (a merge, never a rebase or"
        " force-push), then re-run the stage; approving would ship a tree that"
        " cannot merge."
    ),
    MERGE_GATE_BLOCKED_STATUS: (
        "A prior pipeline PR for this ticket is still open. Merge or close it,"
        " then re-run the stage."
    ),
    STALE_DISPATCH_DISPOSITION: (
        "An earlier dispatch left an open, unmerged PR for this ticket. Land or"
        " close it, then re-run the stage."
    ),
    AWAITING_OPERATOR_DISPOSITION: (
        "The park was an operator-unavailability hold. Re-running the stage, or"
        " draining held tickets, releases it."
    ),
}


# Why a parked row with this blocked_reason sits where it does (#3862). Keyed by
# blocker, because the review_operator_actionable park carries one blocked_reason
# for three producers (a decision contest, an operator checklist, an evidence
# gap). The text is honest-conditional: it never claims delivery for every park.
BLOCKER_GUIDANCE: dict[str, str] = {
    REVIEW_OPERATOR_ACTIONABLE_BLOCKER_REASON: (
        "A review_operator_actionable park holds a finding for the operator. A"
        " decision contest or an operator-action checklist is released by"
        " `cw review settle` (or doing the checklist), then a plain"
        " `cw dev-queue requeue`; `--stage impl --regress` delivers nothing for"
        " those, and on a clean-mode ledger an unsettled contest in any round also"
        " withholds a later evidence-gap finding until it is settled. Only an"
        " evidence-gap hold whose review verdict is still saved is delivered by"
        " `requeue --stage impl --regress` (the codex lane's"
        " `.claude/review-verdict.json`, or a clean-mode ledger round verdict); the"
        " requeue echo says `delivered` or `withheld (<reason>)`. A Claude-native"
        " blocking-mode park saves no verdict and is withheld: settle the finding"
        " or provide the missing capability, then requeue."
    ),
}


# An IMPL ``branch_behind_main`` park (#4145) is released differently from a
# REVIEW one: a plain re-run hands IMPL the conflicted files to resolve, while a
# hand merge is released forward, because a codex IMPL re-run over a hand-made
# merge commit (no impl-complete trailer) makes no change and blocks.
IMPL_BRANCH_STALENESS_GUIDANCE = (
    "The branch conflicts with the default branch. For a row with no review"
    " feedback, re-run IMPL: it is given the conflicted files, then merges and"
    " resolves them. If you merge by hand instead (a merge, never a rebase or"
    " force-push), or the row carries review feedback (its re-run blocks"
    " `review_feedback_stale`), push the merged branch and release it with"
    " `cw dev-queue requeue <ticket> --stage review` (`--stage finalize` on a"
    " lane with no review stage); do not re-run IMPL."
)


def guidance_for(task: TicketTask) -> str | None:
    """The guidance a refusal prepends: the disposition's entry, else the blocker's.

    An IMPL ``branch_behind_main`` park gets :data:`IMPL_BRANCH_STALENESS_GUIDANCE`.
    """
    if (
        task.disposition == BRANCH_STALENESS_GATE_DISPOSITION
        and task.stage == Stage.IMPL
    ):
        return IMPL_BRANCH_STALENESS_GUIDANCE
    return PARK_GUIDANCE.get(task.disposition or "") or BLOCKER_GUIDANCE.get(
        task.blocked_reason or ""
    )
