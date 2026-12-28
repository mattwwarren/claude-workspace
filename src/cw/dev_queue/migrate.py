"""Dev-queue schema migration: raw-payload default-fillers + migrate_dev_queue.

Extracted from the flat ``cw.dev_queue`` module (#1317, part 1). Holds the pure
dict-in / dict-out schema-normalisation layer: the per-task
``_fill_*_default`` helpers, the store-level ``_fill_watched_prs_default``, and
the ``migrate_dev_queue`` entry point that stamps a raw ``dev_queue.json``
payload up to the current schema version. No I/O, no locking — imported by
``cw.dev_queue.storage.load_dev_queue``.
"""

from __future__ import annotations

from typing import Any

from cw.models import (
    DEFAULT_LANE,
    DEFAULT_STAGE,
    DEV_QUEUE_SCHEMA_VERSION,
    PLAN_APPROVED_FINGERPRINT_KEY,
)
from cw.models.gate_release import GATE_RELEASES_KEY


def _fill_task_cost_default(task_raw: dict[str, Any]) -> None:
    """Fill total_cost_usd introduced in dev-queue schema v2."""
    if "total_cost_usd" not in task_raw:
        task_raw["total_cost_usd"] = None


def _fill_lane_default(task_raw: dict[str, Any]) -> None:
    """Fill lane introduced in dev-queue schema v3."""
    if "lane" not in task_raw:
        task_raw["lane"] = DEFAULT_LANE


def _fill_task_stage_default(task_raw: dict[str, Any]) -> None:
    """Fill stage introduced in dev-queue schema v4 (GitHub #612). Idempotent."""
    if "stage" not in task_raw:
        task_raw["stage"] = DEFAULT_STAGE.value


def _fill_task_stage_base_ref_default(task_raw: dict[str, Any]) -> None:
    """Fill stage_base_ref from dev-queue schema v4 (GitHub #612). Idempotent."""
    if "stage_base_ref" not in task_raw:
        task_raw["stage_base_ref"] = None


def _fill_disposition_default(task_raw: dict[str, Any]) -> None:
    """Fill disposition introduced in dev-queue schema v5 (GitHub #310). Idempotent."""
    if "disposition" not in task_raw:
        task_raw["disposition"] = None


def _fill_pr_url_default(task_raw: dict[str, Any]) -> None:
    """Fill pr_url introduced in dev-queue schema v5 (GitHub #310). Idempotent."""
    if "pr_url" not in task_raw:
        task_raw["pr_url"] = None


def _fill_task_completed_at_default(task_raw: dict[str, Any]) -> None:
    """Fill completed_at introduced in dev-queue schema v5 (GitHub #310). Idempotent."""
    if "completed_at" not in task_raw:
        task_raw["completed_at"] = None


def _fill_regress_attempts_default(task_raw: dict[str, Any]) -> None:
    """Fill regress_attempts introduced in schema v6 (GitHub #770). Idempotent."""
    if "regress_attempts" not in task_raw:
        task_raw["regress_attempts"] = 0


def _fill_unproductive_attempts_default(task_raw: dict[str, Any]) -> None:
    """Fill unproductive_attempts introduced in schema v32 (GitHub #1750).

    Legacy rows start at 0 rather than inheriting `attempts`: back-filling the
    old claim count would immediately park every long-running in-flight ticket
    at the ceiling on the first tick after upgrade — the exact false park
    #1750 exists to remove. Idempotent.

    Known, accepted tradeoff (no audit trail emitted here): a ticket that was
    already crashlooping pre-upgrade also gets its counter reset, so it gets a
    bounded extra budget of automated attempts post-migration before the
    ceiling catches it again — silent, one-time, and self-limiting (the
    ceiling still applies going forward)."""
    if "unproductive_attempts" not in task_raw:
        task_raw["unproductive_attempts"] = 0


def _fill_spawn_error_backoff_default(task_raw: dict[str, Any]) -> None:
    """Fill spawn_error_count/next_eligible_at introduced in schema v7 (GitHub #868).

    Idempotent."""
    if "spawn_error_count" not in task_raw:
        task_raw["spawn_error_count"] = 0
    if "next_eligible_at" not in task_raw:
        task_raw["next_eligible_at"] = None


def _fill_pr_state_default(task_raw: dict[str, Any]) -> None:
    """Fill pr_state introduced in dev-queue schema v8 (GitHub #929). Idempotent."""
    if "pr_state" not in task_raw:
        task_raw["pr_state"] = None


def _fill_auto_merge_rearm_owed_defaults(task_raw: dict[str, Any]) -> None:
    """Fill the v54 #2993 re-arm marker fields for old rows."""
    task_raw.setdefault("auto_merge_rearm_pr_url", None)
    task_raw.setdefault("auto_merge_rearm_pr_state", None)
    task_raw.setdefault("auto_merge_rearm_owed_at", None)
    task_raw.setdefault("auto_merge_rearm_attention_at", None)


def _fill_signoff_default(task_raw: dict[str, Any]) -> None:
    """Fill signoff introduced in dev-queue schema v9 (GitHub #990). Idempotent."""
    if "signoff" not in task_raw:
        task_raw["signoff"] = None


def _fill_escalation_defaults(task_raw: dict[str, Any]) -> None:
    """Fill escalation_parked_at/escalation_fired_at introduced in dev-queue
    schema v10 (GitHub #1015, RFC 0008 capstone). Idempotent."""
    if "escalation_parked_at" not in task_raw:
        task_raw["escalation_parked_at"] = None
    if "escalation_fired_at" not in task_raw:
        task_raw["escalation_fired_at"] = None


def _fill_false_park_recovery_backoff_default(task_raw: dict[str, Any]) -> None:
    """Fill false_park_recovery_count/false_park_recovery_next_eligible_at
    introduced in dev-queue schema v11 (GitHub #1030). Idempotent."""
    if "false_park_recovery_count" not in task_raw:
        task_raw["false_park_recovery_count"] = 0
    if "false_park_recovery_next_eligible_at" not in task_raw:
        task_raw["false_park_recovery_next_eligible_at"] = None


def _fill_gate_recipe_failed_default(task_raw: dict[str, Any]) -> None:
    """Fill gate_recipe_failed_at introduced in dev-queue schema v12
    (GitHub #1065, RFC 0009). Idempotent."""
    if "gate_recipe_failed_at" not in task_raw:
        task_raw["gate_recipe_failed_at"] = None


def _fill_escalate_merge_block_default(task_raw: dict[str, Any]) -> None:
    """Fill escalate_merge_block_fired_at introduced in dev-queue schema v14
    (GitHub #1099, RFC 0010 P4). Idempotent."""
    if "escalate_merge_block_fired_at" not in task_raw:
        task_raw["escalate_merge_block_fired_at"] = None


def _fill_request_reviewer_fired_default(task_raw: dict[str, Any]) -> None:
    """Fill request_reviewer_fired_at introduced in dev-queue schema v16
    (GitHub #1197). Idempotent."""
    if "request_reviewer_fired_at" not in task_raw:
        task_raw["request_reviewer_fired_at"] = None


def _fill_auto_fix_ci_fired_default(task_raw: dict[str, Any]) -> None:
    """Fill auto_fix_ci_fired_at introduced in dev-queue schema v17
    (GitHub #1205). Idempotent."""
    if "auto_fix_ci_fired_at" not in task_raw:
        task_raw["auto_fix_ci_fired_at"] = None


def _fill_address_review_fired_default(task_raw: dict[str, Any]) -> None:
    """Fill address_review_fired_at introduced in dev-queue schema v18
    (GitHub #1206). Idempotent."""
    if "address_review_fired_at" not in task_raw:
        task_raw["address_review_fired_at"] = None


def _fill_last_blocked_result_default(task_raw: dict[str, Any]) -> None:
    """Fill last_blocked_result introduced in dev-queue schema v19
    (GitHub #1266). Idempotent."""
    if "last_blocked_result" not in task_raw:
        task_raw["last_blocked_result"] = None


def _fill_cross_repo_override_default(task_raw: dict[str, Any]) -> None:
    """Fill cross_repo_override introduced in dev-queue schema v20
    (GitHub #1198). Idempotent."""
    if "cross_repo_override" not in task_raw:
        task_raw["cross_repo_override"] = False


def _fill_stage_high_water_default(task_raw: dict[str, Any]) -> None:
    """Fill stage_high_water introduced in dev-queue schema v21
    (GitHub #1361), seeded from the task's current stage. Idempotent."""
    if "stage_high_water" not in task_raw:
        task_raw["stage_high_water"] = task_raw.get("stage", DEFAULT_STAGE.value)


def _fill_blocked_reason_default(task_raw: dict[str, Any]) -> None:
    """Fill blocked_reason introduced in dev-queue schema v22
    (GitHub #1511). Idempotent."""
    if "blocked_reason" not in task_raw:
        task_raw["blocked_reason"] = None


def _fill_hold_finalize_default(task_raw: dict[str, Any]) -> None:
    """Fill hold_finalize introduced in dev-queue schema v23
    (GitHub #1160, RFC 0011 A3). Idempotent."""
    if "hold_finalize" not in task_raw:
        task_raw["hold_finalize"] = None


def _fill_attention_digest_buffered_default(task_raw: dict[str, Any]) -> None:
    """Fill attention_digest_buffered_at introduced in dev-queue schema v24
    (GitHub #1162, RFC 0011 A6). Idempotent."""
    if "attention_digest_buffered_at" not in task_raw:
        task_raw["attention_digest_buffered_at"] = None


def _fill_salvage_no_sentinel_at_default(task_raw: dict[str, Any]) -> None:
    """Fill salvage_no_sentinel_at introduced in dev-queue schema v25
    (GitHub #1638). Idempotent."""
    if "salvage_no_sentinel_at" not in task_raw:
        task_raw["salvage_no_sentinel_at"] = None


def _fill_regressed_into_stage_default(task_raw: dict[str, Any]) -> None:
    """Fill regressed_into_stage introduced in dev-queue schema v27
    (GitHub #1794). Idempotent."""
    if "regressed_into_stage" not in task_raw:
        task_raw["regressed_into_stage"] = None


def _fill_finalize_regress_branch_head_default(task_raw: dict[str, Any]) -> None:
    """Fill finalize_regress_branch_head introduced in dev-queue schema v28
    (GitHub #1717). Idempotent."""
    if "finalize_regress_branch_head" not in task_raw:
        task_raw["finalize_regress_branch_head"] = None


def _fill_finalize_regress_merge_conflict_detected_default(
    task_raw: dict[str, Any],
) -> None:
    """Fill finalize_regress_merge_conflict_detected introduced in dev-queue
    schema v43 (GitHub #2421). Idempotent."""
    if "finalize_regress_merge_conflict_detected" not in task_raw:
        task_raw["finalize_regress_merge_conflict_detected"] = False


def _fill_pending_operator_comment_default(task_raw: dict[str, Any]) -> None:
    """Fill pending_operator_comment introduced in dev-queue schema v29
    (GitHub #1730). Idempotent."""
    if "pending_operator_comment" not in task_raw:
        task_raw["pending_operator_comment"] = False


def _fill_plan_approved_at_default(task_raw: dict[str, Any]) -> None:
    """Fill plan_approved_at introduced in dev-queue schema v35. Idempotent."""
    if "plan_approved_at" not in task_raw:
        task_raw["plan_approved_at"] = None


def _fill_plan_approved_fingerprint_default(task_raw: dict[str, Any]) -> None:
    """Fill plan_approved_fingerprint introduced in dev-queue schema v36
    (GitHub #2102). Idempotent.

    None on every pre-v36 row by construction: no fingerprint was ever
    recorded, so the approval those rows carry cannot be bound to a draft and
    Checkpoint 1 re-asks. That is the intended direction — a v35 row's
    unbound approval is exactly the vulnerability this field closes.
    """
    if PLAN_APPROVED_FINGERPRINT_KEY not in task_raw:
        task_raw[PLAN_APPROVED_FINGERPRINT_KEY] = None


def _fill_advisory_note_default(task_raw: dict[str, Any]) -> None:
    """Fill advisory_note introduced in dev-queue schema v37 (GitHub #1762).
    Idempotent.

    None on every pre-v37 row: the note is a live per-tick re-derivation
    (reconcile rewrites or clears it every tick), so there is no historical
    value to reconstruct.
    """
    if "advisory_note" not in task_raw:
        task_raw["advisory_note"] = None


def _fill_codex_orphan_link_default(task_raw: dict[str, Any]) -> None:
    """Fill codex_orphan_session_id/codex_orphan_rescan_next_eligible_at
    introduced in dev-queue schema v39 (GitHub #2307). Idempotent.

    None on every pre-v39 row: a park written before the link existed carries
    no session to follow, so the reconcile-tick re-evaluation sweep never
    selects it and the row behaves exactly as it did before the upgrade.
    """
    if "codex_orphan_session_id" not in task_raw:
        task_raw["codex_orphan_session_id"] = None
    if "codex_orphan_rescan_next_eligible_at" not in task_raw:
        task_raw["codex_orphan_rescan_next_eligible_at"] = None


def _fill_usage_limit_act_default(task_raw: dict[str, Any]) -> None:
    """Fill usage_limit_act introduced in dev-queue schema v41 (GitHub #2324).
    Idempotent, and additive by construction: an intent already on the row is
    never reset, since it is the only record of an act in flight.

    None on every pre-v41 row: no act could have been in flight under a
    schema without the field.
    """
    if "usage_limit_act" not in task_raw:
        task_raw["usage_limit_act"] = None


def _fill_stale_gate_default(task_raw: dict[str, Any]) -> None:
    """Fill stale_gate_detected_at/blocked_on_pr introduced in dev-queue
    schema v30 (GitHub #1713). Idempotent."""
    if "stale_gate_detected_at" not in task_raw:
        task_raw["stale_gate_detected_at"] = None
    if "blocked_on_pr" not in task_raw:
        task_raw["blocked_on_pr"] = None


def _fill_finding_dispositions_default(task_raw: dict[str, Any]) -> None:
    """Fill finding_dispositions introduced in dev-queue schema v31
    (GitHub #1838). Idempotent — and additive by construction: an existing
    ledger is never reset, which is the forward-only contract the field's own
    no-clear-site comment in models/tasks.py describes."""
    if "finding_dispositions" not in task_raw:
        task_raw["finding_dispositions"] = {}


def _fill_ever_spawned_default(task_raw: dict[str, Any]) -> None:
    """Fill ever_spawned introduced in dev-queue schema v33 (GitHub #1631).

    Seeds True, not False, and the direction is the whole point: a legacy row
    carries no record of whether a session was ever spawned for it, so
    assuming the worst would let reconcile's timed-out-merged backstop
    retroactively refuse completions that are in fact legitimate — strictly
    worse than the false-completion #1631 closes. Fail open, and let the one
    write site (dispatch/claim.py) and the one seed site (dev_queue_add) build
    real knowledge going forward.

    Idempotent, and additive by construction: an explicit False set by
    dev_queue_add is never overwritten back to the default, mirroring v31's
    forward-only finding_dispositions filler."""
    if "ever_spawned" not in task_raw:
        task_raw["ever_spawned"] = True


def _fill_pending_fix_dispatch_default(task_raw: dict[str, Any]) -> None:
    """Fill pending_fix_dispatch introduced in dev-queue schema v34
    (GitHub #2017). Idempotent, and additive by construction: an already-
    recorded handoff is never reset, since the record carries the fix loop's
    entire action list and nothing else holds a copy of it."""
    if "pending_fix_dispatch" not in task_raw:
        task_raw["pending_fix_dispatch"] = None


def _fill_fix_dispatch_session_id_default(task_raw: dict[str, Any]) -> None:
    """Fill fix_dispatch_session_id introduced in dev-queue schema v34
    (GitHub #2017). Idempotent."""
    if "fix_dispatch_session_id" not in task_raw:
        task_raw["fix_dispatch_session_id"] = None


def _fill_posted_comments_default(task_raw: dict[str, Any]) -> None:
    """Fill posted_comments introduced in dev-queue schema v70 (GitHub #4598).

    Idempotent, and additive by construction: recorded claims are never reset."""
    if "posted_comments" not in task_raw:
        task_raw["posted_comments"] = []


def _fill_gate_releases_default(task_raw: dict[str, Any]) -> None:
    """Fill gate_releases introduced in dev-queue schema v71 (GitHub #4605).

    Idempotent, and additive by construction: recorded releases are never reset."""
    if GATE_RELEASES_KEY not in task_raw:
        task_raw[GATE_RELEASES_KEY] = []


def _fill_watched_prs_default(raw: dict[str, Any]) -> None:
    """Fill the top-level watched_prs list introduced in schema v15 (#1154).

    Store-level (not per-task), so this takes the raw store dict rather than a
    task dict and is called once outside migrate_dev_queue's per-task loop.
    Idempotent."""
    if "watched_prs" not in raw:
        raw["watched_prs"] = []


def migrate_dev_queue(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalise a raw dev_queue.json payload into a currently-valid shape."""
    tasks = raw.get("tasks")
    if isinstance(tasks, list):
        for task_raw in tasks:
            if isinstance(task_raw, dict):
                _fill_task_cost_default(task_raw)
                _fill_lane_default(task_raw)
                _fill_task_stage_default(task_raw)
                _fill_task_stage_base_ref_default(task_raw)
                _fill_disposition_default(task_raw)
                _fill_pr_url_default(task_raw)
                _fill_task_completed_at_default(task_raw)
                _fill_regress_attempts_default(task_raw)
                _fill_spawn_error_backoff_default(task_raw)
                _fill_pr_state_default(task_raw)
                _fill_auto_merge_rearm_owed_defaults(task_raw)
                _fill_signoff_default(task_raw)
                _fill_escalation_defaults(task_raw)
                _fill_false_park_recovery_backoff_default(task_raw)
                _fill_gate_recipe_failed_default(task_raw)
                _fill_escalate_merge_block_default(task_raw)
                _fill_request_reviewer_fired_default(task_raw)
                _fill_auto_fix_ci_fired_default(task_raw)
                _fill_address_review_fired_default(task_raw)
                _fill_last_blocked_result_default(task_raw)
                _fill_cross_repo_override_default(task_raw)
                _fill_stage_high_water_default(task_raw)
                _fill_blocked_reason_default(task_raw)
                _fill_hold_finalize_default(task_raw)
                _fill_attention_digest_buffered_default(task_raw)
                _fill_salvage_no_sentinel_at_default(task_raw)
                _fill_regressed_into_stage_default(task_raw)
                _fill_finalize_regress_branch_head_default(task_raw)
                _fill_finalize_regress_merge_conflict_detected_default(task_raw)
                _fill_pending_operator_comment_default(task_raw)
                _fill_stale_gate_default(task_raw)
                _fill_finding_dispositions_default(task_raw)
                _fill_pending_fix_dispatch_default(task_raw)
                _fill_fix_dispatch_session_id_default(task_raw)
                _fill_unproductive_attempts_default(task_raw)
                _fill_ever_spawned_default(task_raw)
                _fill_plan_approved_at_default(task_raw)
                _fill_plan_approved_fingerprint_default(task_raw)
                _fill_advisory_note_default(task_raw)
                _fill_codex_orphan_link_default(task_raw)
                _fill_usage_limit_act_default(task_raw)
                _fill_posted_comments_default(task_raw)
                _fill_gate_releases_default(task_raw)
    _fill_watched_prs_default(raw)
    raw["schema_version"] = DEV_QUEUE_SCHEMA_VERSION
    return raw
