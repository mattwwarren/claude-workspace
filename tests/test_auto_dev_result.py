"""Tests for cw.auto_dev_result - sentinel block parser + invariants."""

from __future__ import annotations

import json
import logging
from typing import Any, cast, get_args

import pytest
from pydantic import ValidationError

from cw.auto_dev_result import (
    _AMBIGUITY_GLITCH_PLACEHOLDER_QUESTION,
    _PREMISE_GLITCH_PLACEHOLDER_CLAIM,
    AUTO_DEV_RESULT_CURRENT_SCHEMA_VERSION,
    AWAITING_CI_EVIDENCE_BLOCKER_REASON,
    BLOCKER_REASON_MULTIPLE_RESULT_BLOCKS,
    BLOCKER_REASON_NO_RESULT_EMITTED,
    BLOCKER_REASON_PRIOR_PIPELINE_PR_OPEN,
    BLOCKER_REASON_SCHEMA_VERSION_UNSUPPORTED,
    BLOCKER_REASON_STATUS_UNKNOWN,
    BLOCKER_REASON_VALIDATION_FAILED,
    DESTRUCTIVE_DIRECTIVE_BLOCKER_REASON,
    EMPTY_DIFF_BLOCKER_REASON,
    EXTERNAL_STATE_BLOCKER_REASON,
    FINALIZE_REGRESS_BLOCKER_REASONS,
    FREEFORM_BLOCKER_REASON_PREFIX,
    GATE_NOT_RUN_BLOCKER_REASON,
    GATE_TIMEOUT_BLOCKER_REASON,
    IMPL_COMMENTS_UNREADABLE_AFTER_REGRESS_BLOCKER_REASON,
    KNOWN_BLOCKER_REASONS,
    OPERATOR_UNAVAILABLE_BLOCKER_REASONS,
    PAUSED_FOR_USER_INPUT_STATUSES,
    REVIEW_ENGINE_UNSUPPORTED_BACKEND_BLOCKER_REASON,
    SALVAGE_HOLD_STATUSES,
    SALVAGE_TERMINAL_STATUSES,
    SCOPE_GATED_APPROVAL_STATUSES,
    SCOPE_TIER_SMALL,
    STAGE_FAILURE_STATUSES,
    STAGE_SUCCESS_STATUSES,
    STALE_DISPATCH_BLOCKER_REASON,
    SUPPORTED_SCHEMA_VERSIONS,
    AgentHealthEntry,
    AutoDevResult,
    BlockedResult,
    Health,
    OperatorConstraintsSource,
    RealCommitOutcome,
    Review,
    Status,
    _is_placeholder_sentinel_text,
    extract_block,
    is_documented_example,
    is_known_blocker_reason,
    parse_last_block,
    parse_last_block_in_chunks,
    parse_last_block_per_chunk,
    parse_stdout,
    queue_status_for_terminal_sentinel,
)
from cw.codex_review import (
    CODEX_FIX_CONSTRAINT_VIOLATION,
    CODEX_FIX_DIRTY_START,
    CODEX_FIX_GATE_FAILED,
    CODEX_FIX_GROWTH_BUDGET,
    CODEX_FIX_HOOK_FAILED,
    CODEX_FIX_SCOPE_VIOLATION,
    CODEX_MUST_FIX_MECHANICALLY_REJECTED,
    CODEX_USAGE_LIMIT,
    FIX_LOOP_DIVERGING,
)
from cw.codex_review._verdict._synthesis import _SCOPE_TIER_UNRESOLVABLE
from cw.models import QueueItemStatus
from cw.read_only_guard import READ_ONLY_ROLE_WROTE
from cw.stage_preflight import LEGACY_REASON_ALIASES, PreflightReason
from cw.stage_verification.finalize_result import (
    MERGE_CONFLICT_POST_PUSH,
    PR_ALREADY_TERMINAL,
    SCOPE_TIER_UNRESOLVABLE,
)
from tests._shared.session_seeding import _plan_pending_payload

# ---------------------------------------------------------------------------
# Package-split import guard (#1321)
# ---------------------------------------------------------------------------


def test_auto_dev_result_package_submodules_import_without_cycle() -> None:
    """The schema/parse submodules import with no ImportError (#1321).

    Fast-fails a circular-import regression: parse imports schema at module
    top; a change that made schema reach back into parse at module top would
    surface here as an ImportError before the rest of the suite collects.
    """
    from cw.auto_dev_result import parse, schema

    assert schema is not None
    assert parse is not None


# ---------------------------------------------------------------------------
# Payload helpers — keep round-trippable shapes for each terminal status.
# ---------------------------------------------------------------------------


def _shipped_payload() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "ticket_id": "GEN-1234",
        "status": "shipped",
        "stage_reached": "stage5_post_create",
        "scope": {
            "tier": "small",
            "files": 3,
            "lines_estimate": 42,
            "lines_actual": 47,
            "forbidden_touched": False,
        },
        "plan_source": "linear_existing",
        "branch": "dev/gen-1234-fix-login",
        "worktree_path": "/tmp/wt/gen-1234",
        "fork_point_sha": "abc1234",
        "commits": ["sha1", "sha2"],
        "pr": {
            "number": 42,
            "url": "https://github.com/foo/bar/pull/42",
            "auto_merge": True,
            "base": "main",
        },
        "review": {"must_fix_initial": 0, "should_fix": 1, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "MEDIUM",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "PROCEED",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": None,
        "next_actions": ["wait_for_ci"],
    }


def _review_pending_payload() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "ticket_id": "GEN-3",
        "status": "review_pending_approval",
        "stage_reached": "stage3_review",
        "scope": {
            "tier": "large",
            "files": 12,
            "lines_estimate": 600,
            "lines_actual": 580,
            "forbidden_touched": False,
        },
        "plan_source": "linear_existing",
        "branch": "dev/gen-3",
        "worktree_path": "/tmp/wt/gen-3",
        "fork_point_sha": "def456",
        "commits": ["c1"],
        "pr": None,
        "review": {"must_fix_initial": 2, "should_fix": 0, "fix_cycles_used": 1},
        "health": {
            "lowest_agent_confidence": "MEDIUM",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "PROCEED",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": None,
        "next_actions": ["user_approve_review"],
    }


def _merge_gate_payload() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "ticket_id": "GEN-4",
        "status": "merge_gate_blocked",
        "stage_reached": "stage4a_merge_gate",
        "scope": {
            "tier": "small",
            "files": 2,
            "lines_estimate": 20,
            "lines_actual": 18,
            "forbidden_touched": False,
        },
        "plan_source": "linear_existing",
        "branch": "dev/gen-4",
        "worktree_path": "/tmp/wt/gen-4",
        "fork_point_sha": "fff",
        "commits": ["c1"],
        "pr": None,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "HIGH",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "PROCEED",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": None,
        "next_actions": ["resolve_merge_gate"],
    }


def _scope_exceeded_payload() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "ticket_id": "GEN-5",
        "status": "scope_exceeded",
        "stage_reached": "stage1_plan",
        "scope": {
            "tier": "large",
            "files": 30,
            "lines_estimate": 2000,
            "lines_actual": None,
            "forbidden_touched": False,
        },
        "plan_source": "generated",
        "branch": None,
        "worktree_path": None,
        "fork_point_sha": None,
        "commits": [],
        "pr": None,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "HIGH",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "PROCEED",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": None,
        "next_actions": [],
    }


def _forbidden_area_payload() -> dict[str, Any]:
    p = _scope_exceeded_payload()
    p["ticket_id"] = "GEN-6"
    p["status"] = "forbidden_area"
    p["scope"]["tier"] = "small"
    p["scope"]["files"] = 5
    p["scope"]["lines_estimate"] = 100
    p["scope"]["forbidden_touched"] = True
    return p


def _no_op_payload() -> dict[str, Any]:
    return {
        "schema_version": 3,
        "ticket_id": "GEN-no-op",
        "status": "no_op",
        "stage_reached": "stage1_pre_flight",
        "scope": {
            "tier": "small",
            "files": 0,
            "lines_estimate": 0,
            "lines_actual": None,
            "forbidden_touched": False,
        },
        "plan_source": "none",
        "branch": None,
        "worktree_path": None,
        "fork_point_sha": None,
        "commits": [],
        "pr": None,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "HIGH",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "PROCEED",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": None,
        "next_actions": ["close_issue_as_completed"],
    }


def _blocked_payload(blocker_reason: str = "impl_failed") -> dict[str, Any]:
    return {
        "schema_version": 1,
        "ticket_id": "GEN-7",
        "status": "blocked",
        "stage_reached": "stage2_impl",
        "scope": {
            "tier": "small",
            "files": 4,
            "lines_estimate": 80,
            "lines_actual": 60,
            "forbidden_touched": False,
        },
        "plan_source": "linear_existing",
        "branch": "dev/gen-7",
        "worktree_path": "/tmp/wt/gen-7",
        "fork_point_sha": "aaa",
        "commits": ["c1"],
        "pr": None,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "LOW",
            "any_incomplete_risk": True,
            "shortcuts": ["skipped lint"],
            "recommendation": "EXIT_FOR_HUMAN_REVIEW",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": ["impl agent reported BLOCK"],
        "blocker": {
            "stage": "stage2_impl",
            "reason": blocker_reason,
            "details": "tests failed twice",
        },
        "next_actions": [],
    }


def _ambiguities_pending_payload() -> dict[str, Any]:
    return {
        "schema_version": 4,
        "ticket_id": "GEN-ambig",
        "status": "ambiguities_pending_resolution",
        "stage_reached": "stage1_plan",
        "scope": {
            "tier": "small",
            "files": 3,
            "lines_estimate": 80,
            "lines_actual": None,
            "forbidden_touched": False,
        },
        "plan_source": "generated",
        "branch": None,
        "worktree_path": None,
        "fork_point_sha": None,
        "commits": [],
        "pr": None,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "HIGH",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "PROCEED",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": None,
        "ambiguities": [
            {
                "question": "Should the enum be open or closed?",
                "plan_assumption": "closed",
                "alternatives": ["open"],
                "why_it_matters": "affects consumer contract",
                "ticket_evidence": "option 1 in the ticket",
            }
        ],
        "premises": [],
        "next_actions": ["user_resolve_ambiguities"],
    }


def _premises_pending_payload() -> dict[str, Any]:
    return {
        "schema_version": 4,
        "ticket_id": "GEN-premise",
        "status": "premises_pending_verification",
        "stage_reached": "stage1_plan",
        "scope": {
            "tier": "small",
            "files": 2,
            "lines_estimate": 40,
            "lines_actual": None,
            "forbidden_touched": False,
        },
        "plan_source": "github_issue_existing",
        "branch": None,
        "worktree_path": None,
        "fork_point_sha": None,
        "commits": [],
        "pr": None,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "HIGH",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "PROCEED",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": None,
        "ambiguities": [],
        "premises": [
            {
                "claim": "The existing PR #198 codified a deliberate decision",
                "plan_depends_on_it_for": "deciding whether to override §4.4",
                "how_to_verify": "read PR #198 body",
            }
        ],
        "next_actions": ["user_verify_premises"],
    }


def _premise_item(
    *,
    claim: str = "some claim",
    verified: Any = None,
    resolution: Any = None,
    **extra: Any,
) -> dict[str, Any]:
    item: dict[str, Any] = {"claim": claim}
    if verified is not None:
        item["verified"] = verified
    if resolution is not None:
        item["resolution"] = resolution
    item.update(extra)
    return item


def _wrap_sentinel(payload: dict[str, Any]) -> str:
    body = json.dumps(payload)
    return f"some narrative\n<<<AUTO_DEV_RESULT\n{body}\nAUTO_DEV_RESULT>>>\n"


# ---------------------------------------------------------------------------
# Status round-trips
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload_factory",
    [
        _shipped_payload,
        _plan_pending_payload,
        _review_pending_payload,
        _merge_gate_payload,
        _scope_exceeded_payload,
        _forbidden_area_payload,
        _blocked_payload,
        _no_op_payload,
        _ambiguities_pending_payload,
        _premises_pending_payload,
    ],
)
class TestStatusRoundTrips:
    def test_parses_clean(self, payload_factory: Any) -> None:
        result = parse_stdout(_wrap_sentinel(payload_factory()))
        assert isinstance(result, AutoDevResult)
        assert result.status == payload_factory()["status"]

    def test_round_trip_preserves_status(self, payload_factory: Any) -> None:
        payload = payload_factory()
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, AutoDevResult)
        # model_dump round-trip preserves the status enum
        dumped = result.model_dump(mode="json")
        assert dumped["status"] == payload["status"]


# ---------------------------------------------------------------------------
# §6 Failure modes
# ---------------------------------------------------------------------------


class TestSentinelFailureModes:
    def test_no_sentinel_at_all(self) -> None:
        result = parse_stdout("just narrative, no block here\n")
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "no_result_emitted"

    def test_open_sentinel_no_close(self) -> None:
        text = '<<<AUTO_DEV_RESULT\n{"schema_version": 1\n... crashed mid-emit'
        result = parse_stdout(text)
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "no_result_emitted"
        assert "opening sentinel present" in result.blocker.details

    def test_malformed_json(self) -> None:
        text = "<<<AUTO_DEV_RESULT\n{not json,,,}\nAUTO_DEV_RESULT>>>\n"
        result = parse_stdout(text)
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "no_result_emitted"
        assert "JSON parse failed" in result.blocker.details

    def test_unsupported_schema_version(self) -> None:
        payload = _shipped_payload()
        payload["schema_version"] = 99
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "schema_version_unsupported"

    def test_schema_v2_accepted(self) -> None:
        # A v1-shape payload should round-trip cleanly under schema_version=2;
        # the only v2-exclusive surface is the no_op status, but every other
        # field is unchanged.
        payload = _shipped_payload()
        payload["schema_version"] = 2
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, AutoDevResult)
        assert result.schema_version == 2

    def test_missing_schema_version(self) -> None:
        payload = _shipped_payload()
        del payload["schema_version"]
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "schema_version_unsupported"

    def test_unknown_status(self) -> None:
        payload = _shipped_payload()
        payload["status"] = "exploded"
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "status_unknown"
        assert "exploded" in result.blocker.details

    def test_multiple_blocks(self) -> None:
        text = (
            _wrap_sentinel(_shipped_payload())
            + "extra noise\n"
            + _wrap_sentinel(_plan_pending_payload())
        )
        result = parse_stdout(text)
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "multiple_result_blocks"
        assert "count=2" in result.blocker.details

    def test_top_level_not_an_object(self) -> None:
        text = "<<<AUTO_DEV_RESULT\n[1, 2, 3]\nAUTO_DEV_RESULT>>>\n"
        result = parse_stdout(text)
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "no_result_emitted"

    def test_validation_failure_surfaces_blocked(self) -> None:
        # Invariant violation: shipped without pr → ValidationError → blocked.
        payload = _shipped_payload()
        payload["pr"] = None
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "validation_failed"


class TestSchemaVersionSkew:
    """schema_version one-version look-ahead tolerance (issue #395)."""

    def test_schema_version_max_plus_one_parsed_best_effort(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        payload = _shipped_payload()
        payload["schema_version"] = max(SUPPORTED_SCHEMA_VERSIONS) + 1
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, AutoDevResult)
        assert result.status == "shipped"
        assert result.schema_version == max(SUPPORTED_SCHEMA_VERSIONS)
        assert any("schema-bump skew" in rec.message for rec in caplog.records)

    def test_schema_version_max_plus_two_still_rejected(self) -> None:
        payload = _shipped_payload()
        payload["schema_version"] = max(SUPPORTED_SCHEMA_VERSIONS) + 2
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "schema_version_unsupported"


# ---------------------------------------------------------------------------
# Sentinel framing edge cases
# ---------------------------------------------------------------------------


class TestSentinelFraming:
    def test_extra_noise_before_and_after(self) -> None:
        text = (
            "lots of pre-noise\n"
            "more lines\n" + _wrap_sentinel(_shipped_payload()) + "trailing CI url\n"
        )
        result = parse_stdout(text)
        assert isinstance(result, AutoDevResult)
        assert result.status == "shipped"

    def test_extract_block_returns_none_when_absent(self) -> None:
        assert extract_block("nothing here") is None

    def test_extract_block_returns_inner_text(self) -> None:
        text = _wrap_sentinel(_shipped_payload())
        inner = extract_block(text)
        assert inner is not None
        assert json.loads(inner)["status"] == "shipped"

    def test_narrative_quoting_sentinel_doesnt_break_parse(self) -> None:
        # If narrative happens to mention the literal sentinel string but
        # without a complete pair, it must not be extracted.
        text = "the agent said: <<<AUTO_DEV_RESULT is the sentinel\n" + _wrap_sentinel(
            _shipped_payload()
        )
        result = parse_stdout(text)
        assert isinstance(result, AutoDevResult)


# ---------------------------------------------------------------------------
# Code-fence stripping
# ---------------------------------------------------------------------------


class TestCodeFenceStripping:
    """parse_stdout must handle code-fence-wrapped JSON payloads."""

    def test_json_fence_parses_same_as_raw(self) -> None:
        """```json\n...\n``` wrapper produces same AutoDevResult as raw JSON."""
        payload = _shipped_payload()
        body = json.dumps(payload)
        text = (
            f"narrative\n<<<AUTO_DEV_RESULT\n```json\n{body}\n```\nAUTO_DEV_RESULT>>>\n"
        )
        result = parse_stdout(text)
        assert isinstance(result, AutoDevResult)
        assert result.status == "shipped"

    def test_plain_fence_parses_same_as_raw(self) -> None:
        """```\n...\n``` (no language specifier) also parses."""
        payload = _shipped_payload()
        body = json.dumps(payload)
        text = f"narrative\n<<<AUTO_DEV_RESULT\n```\n{body}\n```\nAUTO_DEV_RESULT>>>\n"
        result = parse_stdout(text)
        assert isinstance(result, AutoDevResult)
        assert result.status == "shipped"

    def test_misformed_fence_wrong_language_fails(self) -> None:
        """Unknown language spec (typescript) is NOT stripped; json.loads rejects it."""
        payload = _shipped_payload()
        body = json.dumps(payload)
        sentinel = "<<<AUTO_DEV_RESULT\n```typescript\n"
        text = f"narrative\n{sentinel}{body}\n```\nAUTO_DEV_RESULT>>>\n"
        result = parse_stdout(text)
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "no_result_emitted"

    def test_misformed_fence_no_closing_fails(self) -> None:
        """```json\n... without closing ``` is NOT stripped — json.loads rejects it."""
        payload = _shipped_payload()
        body = json.dumps(payload)
        text = f"narrative\n<<<AUTO_DEV_RESULT\n```json\n{body}\nAUTO_DEV_RESULT>>>\n"
        result = parse_stdout(text)
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "no_result_emitted"


# ---------------------------------------------------------------------------
# Loose fallback: code-fenced JSON without AUTO_DEV_RESULT markers (GH #337)
# ---------------------------------------------------------------------------


class TestLooseFallback:
    """parse_stdout must recover a valid payload from bare code-fenced JSON."""

    def test_json_fence_without_markers_parses(self) -> None:
        """```json\\n{...}\\n``` without markers is accepted as a loose fallback."""
        payload = _shipped_payload()
        body = json.dumps(payload)
        text = f"narrative\n\n```json\n{body}\n```\n"
        result = parse_stdout(text)
        assert isinstance(result, AutoDevResult)
        assert result.status == "shipped"

    def test_plain_fence_without_markers_parses(self) -> None:
        """```\\n{...}\\n``` (no language tag) is also accepted."""
        payload = _shipped_payload()
        body = json.dumps(payload)
        text = f"All done:\n\n```\n{body}\n```\n"
        result = parse_stdout(text)
        assert isinstance(result, AutoDevResult)
        assert result.status == "shipped"

    def test_last_fence_wins_when_multiple(self) -> None:
        """When multiple code fences exist, the last auto-dev-shaped one is used."""
        shipped = _shipped_payload()
        plan = _plan_pending_payload()
        shipped_body = json.dumps(shipped)
        plan_body = json.dumps(plan)
        text = f"```json\n{shipped_body}\n```\nmore\n```json\n{plan_body}\n```\n"
        result = parse_stdout(text)
        assert isinstance(result, AutoDevResult)
        assert result.status == "plan_pending_approval"

    def test_non_auto_dev_fence_not_accepted(self) -> None:
        """A code fence without schema_version+status is not treated as a sentinel."""
        text = '```json\n{"foo": "bar"}\n```\n'
        result = parse_stdout(text)
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "no_result_emitted"

    def test_opening_sentinel_present_takes_precedence(self) -> None:
        """If the opening sentinel IS present (but close is missing), the
        crash-mid-emit path fires — loose fallback does NOT apply."""
        payload = _shipped_payload()
        body = json.dumps(payload)
        # Has the opening marker but no close; also has a bare code fence.
        text = f"<<<AUTO_DEV_RESULT\n```json\n{body}\n```\n"
        result = parse_stdout(text)
        assert isinstance(result, BlockedResult)
        assert "opening sentinel present" in result.blocker.details

    def test_invalid_json_fence_skipped_valid_earlier_one_used(self) -> None:
        """Invalid-JSON fence at end is skipped; earlier valid one is used.

        _extract_loose_sentinel_json iterates reversed (last fence first).  The
        last fence here contains unparseable text — exercises the JSONDecodeError
        branch — then falls back to the earlier valid fence.
        """
        payload = _shipped_payload()
        body = json.dumps(payload)
        # Valid fence FIRST; invalid fence LAST (scanned first in reversed order).
        text = f"```json\n{body}\n```\n\n```json\nnot parseable at all\n```\n"
        result = parse_stdout(text)
        assert isinstance(result, AutoDevResult)
        assert result.status == "shipped"

    def test_loose_fallback_preserves_all_fields(self) -> None:
        """Loose-parsed result round-trips all required fields correctly."""
        payload = _shipped_payload()
        body = json.dumps(payload)
        text = f"worker output:\n\n```json\n{body}\n```\n"
        result = parse_stdout(text)
        assert isinstance(result, AutoDevResult)
        assert result.ticket_id == payload["ticket_id"]
        assert result.pr is not None
        assert result.pr.number == payload["pr"]["number"]


# ---------------------------------------------------------------------------
# Cross-field invariants (per the owner's comment + §3-§5)
# ---------------------------------------------------------------------------


class TestInvariants:
    def test_shipped_requires_pr(self) -> None:
        p = _shipped_payload()
        p["pr"] = None
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_non_shipped_rejects_pr(self) -> None:
        p = _plan_pending_payload()
        p["pr"] = {
            "number": 1,
            "url": "x",
            "auto_merge": True,
            "base": "main",
        }
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_blocked_requires_blocker(self) -> None:
        p = _blocked_payload()
        p["blocker"] = None
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_blocked_plan_scope_drift_round_trips_all_invariants(self) -> None:
        """#1779: the Step 2.5 scope-conformance exit needs no schema change.

        Characterization test — ``blocker.reason`` is an open enum (§4.2), so
        ``plan_scope_drift`` must validate with zero parser/schema edits. Guards
        against a future accidental tightening of ``reason`` into a Literal.
        """
        p = _blocked_payload(blocker_reason="plan_scope_drift")
        p["blocker"]["details"] = (
            "Step 2.5 gate 2: 17 files outside the plan's enumeration "
            "(allowed 7). Extra: src/cw/a.py, src/cw/b.py, tests/test_c.py"
        )

        result = AutoDevResult.model_validate(p)

        assert result.status == "blocked"
        assert result.blocker is not None
        assert result.blocker.reason == "plan_scope_drift"
        assert result.blocker.stage == "stage2_impl"
        assert "src/cw/a.py" in result.blocker.details
        # Post-impl statuses must carry a real lines_actual (schema.py:718-734).
        assert result.stage_reached == "stage2_impl"
        assert result.scope.lines_actual is not None
        # Not a FINALIZE-regress reason — the park is terminal for the operator.
        assert "plan_scope_drift" not in FINALIZE_REGRESS_BLOCKER_REASONS

    def test_non_blocked_rejects_blocker(self) -> None:
        p = _shipped_payload()
        p["blocker"] = {"stage": "x", "reason": "y", "details": ""}
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_shipped_requires_wait_for_ci(self) -> None:
        p = _shipped_payload()
        p["next_actions"] = []
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_non_shipped_rejects_wait_for_ci(self) -> None:
        p = _plan_pending_payload()
        p["next_actions"] = ["wait_for_ci"]
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_downgrade_applied_requires_review_pending_small(self) -> None:
        # downgrade=True on a shipped payload (which is also small) is
        # rejected because the status must be review_pending_approval.
        p = _shipped_payload()
        p["health"]["downgrade_applied"] = True
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_downgrade_applied_accepted_on_review_pending_small(self) -> None:
        p = _review_pending_payload()
        p["scope"]["tier"] = "small"
        p["health"]["downgrade_applied"] = True
        # large→small swap also needs lines_actual present; already set
        result = AutoDevResult.model_validate(p)
        assert result.health.downgrade_applied is True

    def test_merge_gate_blocked_accepts_large_tier(self) -> None:
        # Issue #430 case 3: tier constraint on merge_gate_blocked relaxed.
        # A large ticket that hit a merge gate is no longer rejected.
        p = _merge_gate_payload()
        p["scope"]["tier"] = "large"
        result = AutoDevResult.model_validate(p)
        assert result.status == "merge_gate_blocked"
        assert result.scope.tier == "large"

    def test_pre_branch_status_rejects_branch(self) -> None:
        p = _plan_pending_payload()
        p["branch"] = "dev/sneak"
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_stage1_plan_requires_lines_actual_null(self) -> None:
        p = _plan_pending_payload()
        p["scope"]["lines_actual"] = 50
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_post_impl_requires_lines_actual_present(self) -> None:
        p = _shipped_payload()
        p["scope"]["lines_actual"] = None
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_terminal_reject_rejects_next_actions(self) -> None:
        p = _scope_exceeded_payload()
        p["next_actions"] = ["something"]
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_no_op_rejected_at_schema_v1(self) -> None:
        # Per §8: new status values only valid at the version that introduced
        # them. A v1-tagged payload with status=no_op is a producer bug —
        # surface as validation_failed rather than silently accepting.
        p = _no_op_payload()
        p["schema_version"] = 1
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "validation_failed"

    def test_no_op_rejects_branch(self) -> None:
        # no_op is a pre-branch status — emitting a branch is a contract
        # violation.
        p = _no_op_payload()
        p["branch"] = "dev/sneak"
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_no_op_rejects_pr(self) -> None:
        p = _no_op_payload()
        p["pr"] = {"number": 1, "url": "x", "auto_merge": True, "base": "main"}
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_blocker_reason_is_open_enum(self) -> None:
        # The producer can emit reasons we've never seen; consumers must
        # accept them rather than forcing a closed Literal.
        p = _blocked_payload()
        p["blocker"]["reason"] = "future_unknown_reason"
        result = AutoDevResult.model_validate(p)
        assert result.blocker is not None
        assert result.blocker.reason == "future_unknown_reason"


# ---------------------------------------------------------------------------
# Known-reason registry — warn-only, never a gate (#2097)
# ---------------------------------------------------------------------------


class TestKnownBlockerReasons:
    """KNOWN_BLOCKER_REASONS + the Blocker warn-only validator (#2097).

    The incident this guards: a session emitted an invented
    ``blocker.reason`` that read exactly like a documented routing code, and
    nothing anywhere said otherwise. The registry makes that visible; it must
    never make it *fail*, because ``blocker.reason`` stays an open enum (§4.2).
    """

    _UNKNOWN = "stale_branch_restart_directed"

    def test_unknown_reason_still_parses(self) -> None:
        """Open-enum contract survives the registry: warn, never reject."""
        p = _blocked_payload()
        p["blocker"]["reason"] = self._UNKNOWN
        result = AutoDevResult.model_validate(p)
        assert result.blocker is not None
        assert result.blocker.reason == self._UNKNOWN

    def test_unknown_reason_logs_a_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        p = _blocked_payload()
        p["blocker"]["reason"] = self._UNKNOWN
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            AutoDevResult.model_validate(p)
        assert f"blocker_reason_unknown reason={self._UNKNOWN}" in caplog.text

    def test_registered_reason_logs_nothing(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        p = _blocked_payload()
        p["blocker"]["reason"] = "review_blocked"
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            AutoDevResult.model_validate(p)
        assert "blocker_reason_unknown" not in caplog.text

    def test_external_state_block_reason_round_trips(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """external_state_block (#2320) is registered: it round-trips through
        the model and logs no unknown-reason warning."""
        p = _blocked_payload(EXTERNAL_STATE_BLOCKER_REASON)
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            result = AutoDevResult.model_validate(p)
        assert result.blocker is not None
        assert result.blocker.reason == EXTERNAL_STATE_BLOCKER_REASON
        assert "blocker_reason_unknown" not in caplog.text

    def test_freeform_prefix_suppresses_the_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """`x_` is the declared freeform namespace, not an accident."""
        p = _blocked_payload()
        p["blocker"]["reason"] = "x_producer_local_experiment"
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            result = AutoDevResult.model_validate(p)
        assert "blocker_reason_unknown" not in caplog.text
        assert result.blocker is not None
        assert result.blocker.reason == "x_producer_local_experiment"

    def test_is_known_blocker_reason_predicate(self) -> None:
        assert is_known_blocker_reason("agent_block")
        assert is_known_blocker_reason(DESTRUCTIVE_DIRECTIVE_BLOCKER_REASON)
        assert is_known_blocker_reason(f"{FREEFORM_BLOCKER_REASON_PREFIX}anything")
        assert not is_known_blocker_reason(self._UNKNOWN)

    def test_registry_absorbs_the_module_level_constants(self) -> None:
        """The four pre-existing schema.py reason constants are all members."""
        assert EMPTY_DIFF_BLOCKER_REASON in KNOWN_BLOCKER_REASONS
        assert STALE_DISPATCH_BLOCKER_REASON in KNOWN_BLOCKER_REASONS
        assert FINALIZE_REGRESS_BLOCKER_REASONS <= KNOWN_BLOCKER_REASONS
        assert OPERATOR_UNAVAILABLE_BLOCKER_REASONS <= KNOWN_BLOCKER_REASONS

    def test_codex_plan_reasons_registered(self) -> None:
        """#3060: gate set B's two reasons are known, with the owner's literals."""
        from cw.codex_plan import CODEX_PLAN_ARTIFACT_MISSING, CODEX_PLAN_GATE_FAILED

        assert CODEX_PLAN_ARTIFACT_MISSING == "codex_plan_artifact_missing"
        assert CODEX_PLAN_GATE_FAILED == "codex_plan_gate_failed"
        assert CODEX_PLAN_ARTIFACT_MISSING in KNOWN_BLOCKER_REASONS
        assert CODEX_PLAN_GATE_FAILED in KNOWN_BLOCKER_REASONS

    def test_external_state_block_reason_registered(self) -> None:
        """external_state_block (#2320) is a known reason with the exact
        literal value producer skills must emit."""
        assert EXTERNAL_STATE_BLOCKER_REASON == "external_state_block"
        assert EXTERNAL_STATE_BLOCKER_REASON in KNOWN_BLOCKER_REASONS
        assert is_known_blocker_reason(EXTERNAL_STATE_BLOCKER_REASON)

    def test_review_engine_unsupported_backend_reason_registered(self) -> None:
        """#3216: the engine-refusal reason is pinned and known."""
        assert (
            REVIEW_ENGINE_UNSUPPORTED_BACKEND_BLOCKER_REASON
            == "review_engine_unsupported_backend"
        )
        assert REVIEW_ENGINE_UNSUPPORTED_BACKEND_BLOCKER_REASON in KNOWN_BLOCKER_REASONS

    def test_registry_covers_the_parse_side_synthetic_reasons(self) -> None:
        """Lockstep guard: parse.py owns these literals, the registry restates
        them (schema.py cannot import parse.py — parse.py imports schema.py)."""
        assert {
            BLOCKER_REASON_MULTIPLE_RESULT_BLOCKS,
            BLOCKER_REASON_NO_RESULT_EMITTED,
            BLOCKER_REASON_PRIOR_PIPELINE_PR_OPEN,
            BLOCKER_REASON_SCHEMA_VERSION_UNSUPPORTED,
            BLOCKER_REASON_STATUS_UNKNOWN,
            BLOCKER_REASON_VALIDATION_FAILED,
        } <= KNOWN_BLOCKER_REASONS

    def test_registry_covers_the_codex_review_reasons(self) -> None:
        """Same lockstep for cw.codex_review._const's blocker reasons."""
        assert CODEX_MUST_FIX_MECHANICALLY_REJECTED in KNOWN_BLOCKER_REASONS
        assert FIX_LOOP_DIVERGING in KNOWN_BLOCKER_REASONS
        # #4249: the read-only guard's refusal reason.
        assert READ_ONLY_ROLE_WROTE in KNOWN_BLOCKER_REASONS
        # #4171: the codex usage-limit park, pinned to the _const copy.
        assert CODEX_USAGE_LIMIT in KNOWN_BLOCKER_REASONS
        # #2633: the four new fix-loop guard reasons, plus the sensitive-path
        # park that rendered "(unrecognized)" before it was registered.
        assert {
            CODEX_FIX_CONSTRAINT_VIOLATION,
            CODEX_FIX_DIRTY_START,
            CODEX_FIX_GATE_FAILED,
            CODEX_FIX_GROWTH_BUDGET,
            CODEX_FIX_HOOK_FAILED,
            CODEX_FIX_SCOPE_VIOLATION,
        } <= KNOWN_BLOCKER_REASONS

    def test_registry_covers_every_stage_preflight_reason(self) -> None:
        """RFC 0019 H2 (#3709): every stage pre-flight park reason is known."""
        assert {r.value for r in PreflightReason} <= KNOWN_BLOCKER_REASONS

    def test_registry_covers_the_binding_reasons_and_their_legacy_aliases(
        self,
    ) -> None:
        """RFC 0019 H2b (#3744): new names registered, old ones only by alias."""
        from cw.models import DispatchSkipReason

        assert {
            PreflightReason.BINDING_UNBOUND.value,
            PreflightReason.BINDING_UNREACHABLE.value,
            PreflightReason.BINDING_TOOL_MISSING.value,
            DispatchSkipReason.BINDING_BLOCKED.value,
        } <= KNOWN_BLOCKER_REASONS
        for old in ("tracker_mcp_gate", "tracker_mcp_gate_blocked"):
            assert old not in KNOWN_BLOCKER_REASONS
            assert is_known_blocker_reason(old)

    def test_old_stage_reasons_are_known_through_their_alias(self) -> None:
        """A row parked before H2 under an old stage reason is still known."""
        assert "finalize_unsupported_backend" not in KNOWN_BLOCKER_REASONS
        for old in LEGACY_REASON_ALIASES:
            assert is_known_blocker_reason(old)

    def test_agent_block_reason_is_named_and_registered(self) -> None:
        """#3438: one named constant behind every codex ``agent_block``."""
        from cw.auto_dev_result.schema._vocab import AGENT_BLOCK_BLOCKER_REASON
        from cw.stage_verification.finalize_result import AGENT_BLOCK

        assert AGENT_BLOCK_BLOCKER_REASON == "agent_block"
        assert AGENT_BLOCK == AGENT_BLOCK_BLOCKER_REASON
        assert AGENT_BLOCK_BLOCKER_REASON in KNOWN_BLOCKER_REASONS
        assert AGENT_BLOCK_BLOCKER_REASON in FINALIZE_REGRESS_BLOCKER_REASONS

    def test_plan_station_reasons_are_named_and_registered(self) -> None:
        """#3499: the two plan-station block reasons are named constants."""
        from cw.auto_dev_result.schema._vocab import (
            PLAN_UNREVIEWABLE_BLOCKER_REASON,
            PLAN_UNSOUND_BLOCKER_REASON,
        )

        assert PLAN_UNREVIEWABLE_BLOCKER_REASON == "plan_unreviewable"
        assert PLAN_UNSOUND_BLOCKER_REASON == "plan_unsound"
        assert PLAN_UNREVIEWABLE_BLOCKER_REASON in KNOWN_BLOCKER_REASONS
        assert PLAN_UNSOUND_BLOCKER_REASON in KNOWN_BLOCKER_REASONS

    def test_plan_review_round_reasons_are_named_and_registered(self) -> None:
        """#4254: the review rounds' unconverged and deadlock exits."""
        from cw.auto_dev_result.schema._vocab import (
            PLAN_REVIEW_DEADLOCK_BLOCKER_REASON,
            PLAN_REVIEW_UNCONVERGED_BLOCKER_REASON,
        )

        assert PLAN_REVIEW_UNCONVERGED_BLOCKER_REASON == "plan_review_unconverged"
        assert PLAN_REVIEW_DEADLOCK_BLOCKER_REASON == "plan_review_deadlock"
        assert PLAN_REVIEW_UNCONVERGED_BLOCKER_REASON in KNOWN_BLOCKER_REASONS
        assert PLAN_REVIEW_DEADLOCK_BLOCKER_REASON in KNOWN_BLOCKER_REASONS


class TestCodexFinalizeReasonLockstep:
    """#3062: ``_vocab`` restates the codex FINALIZE executor's owner constants.

    ``schema`` cannot import ``cw.codex_finalize`` (it imports the schema), so
    the three new literals are spelled in ``KNOWN_BLOCKER_REASONS`` and pinned
    here to the constants ``stage_verification/finalize_result.py`` owns.
    """

    def test_literals_equal_the_owner_constants(self) -> None:
        assert PR_ALREADY_TERMINAL == "pr_already_terminal"
        assert MERGE_CONFLICT_POST_PUSH == "merge_conflict_post_push"
        assert SCOPE_TIER_UNRESOLVABLE == "scope_tier_unresolvable"

    def test_every_owner_constant_is_registered(self) -> None:
        assert {
            PR_ALREADY_TERMINAL,
            MERGE_CONFLICT_POST_PUSH,
            SCOPE_TIER_UNRESOLVABLE,
        } <= KNOWN_BLOCKER_REASONS
        for reason in (
            PR_ALREADY_TERMINAL,
            MERGE_CONFLICT_POST_PUSH,
            SCOPE_TIER_UNRESOLVABLE,
        ):
            assert is_known_blocker_reason(reason)

    def test_scope_tier_unresolvable_matches_the_synthesis_constant(self) -> None:
        """The codex review synthesis path already emits this literal."""
        assert SCOPE_TIER_UNRESOLVABLE == _SCOPE_TIER_UNRESOLVABLE


# ---------------------------------------------------------------------------
# Phase B + E — Blocker context and retry semantics (#174)
# ---------------------------------------------------------------------------


class TestBlockerPhaseBE:
    def test_v2_block_without_new_fields_still_parses(self) -> None:
        """Back-compat: producers on v1/v2 emit no new fields; parser accepts."""
        p = _blocked_payload()
        result = AutoDevResult.model_validate(p)
        assert isinstance(result.blocker, type(result.blocker))
        assert result.blocker is not None
        assert result.blocker.exception_type is None
        assert result.blocker.message is None
        assert result.blocker.recovery_hint is None
        assert result.blocker.retry_eligible is None
        assert result.blocker.retry_delay_seconds is None

    def test_phase_b_fields_round_trip(self) -> None:
        p = _blocked_payload()
        p["blocker"].update(
            {
                "exception_type": "PlanValidationError",
                "message": (
                    "Plan contains MUST_FIX findings that persist after revision"
                ),
                "recovery_hint": "Manual review required; update plan and retry",
            },
        )
        result = AutoDevResult.model_validate(p)
        assert result.blocker is not None
        assert result.blocker.exception_type == "PlanValidationError"
        assert "MUST_FIX" in (result.blocker.message or "")
        assert "Manual review" in (result.blocker.recovery_hint or "")

    def test_phase_e_retry_eligible_with_delay(self) -> None:
        p = _blocked_payload()
        p["blocker"].update(
            {
                "reason": "ci_timeout",
                "retry_eligible": True,
                "retry_delay_seconds": 120,
            },
        )
        result = AutoDevResult.model_validate(p)
        assert result.blocker is not None
        assert result.blocker.retry_eligible is True
        assert result.blocker.retry_delay_seconds == 120

    def test_phase_e_retry_ineligible_no_delay(self) -> None:
        p = _blocked_payload()
        p["blocker"].update(
            {
                "reason": "plan_unreviewable",
                "retry_eligible": False,
                "retry_delay_seconds": None,
            },
        )
        result = AutoDevResult.model_validate(p)
        assert result.blocker is not None
        assert result.blocker.retry_eligible is False
        assert result.blocker.retry_delay_seconds is None

    def test_retry_delay_without_eligible_rejected(self) -> None:
        # A delay only makes sense when the orchestrator is allowed to retry.
        p = _blocked_payload()
        p["blocker"].update(
            {"retry_eligible": False, "retry_delay_seconds": 30},
        )
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_retry_delay_negative_rejected(self) -> None:
        p = _blocked_payload()
        p["blocker"].update(
            {"retry_eligible": True, "retry_delay_seconds": -5},
        )
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_phase_b_and_e_together_on_v3_block(self) -> None:
        p = _blocked_payload()
        p["schema_version"] = 3
        p["blocker"].update(
            {
                "reason": "ci_timeout",
                "exception_type": "CITimeoutError",
                "message": "CI did not complete within 30 minutes",
                "recovery_hint": "Re-dispatch with a 2-minute delay",
                "retry_eligible": True,
                "retry_delay_seconds": 120,
            },
        )
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.blocker is not None
        assert result.blocker.exception_type == "CITimeoutError"
        assert result.blocker.retry_eligible is True
        assert result.blocker.retry_delay_seconds == 120


# ---------------------------------------------------------------------------
# stage1_pre_flight + plan_source=none (v3, with v2 backward-compat exception)
# ---------------------------------------------------------------------------


class TestPreFlightNoOp:
    def test_no_op_payload_round_trips(self) -> None:
        """v3 pre-flight no-op payload serializes and parses correctly."""
        result = parse_stdout(_wrap_sentinel(_no_op_payload()))
        assert isinstance(result, AutoDevResult)
        assert result.status == "no_op"
        assert result.stage_reached == "stage1_pre_flight"
        assert result.plan_source == "none"

    def test_no_op_payload_v2_backward_compat(self) -> None:
        """Pre-flight shape accepted under schema_version=2 (rollout exception)."""
        p = _no_op_payload()
        p["schema_version"] = 2
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "no_op"
        assert result.stage_reached == "stage1_pre_flight"
        assert result.plan_source == "none"
        assert result.schema_version == 2

    def test_no_op_with_stray_pr_coerced_to_clean_no_op(self) -> None:
        """parse_stdout coerces no_op+non-null pr to a clean no_op (issue #367).

        A producer bug emitted status=no_op alongside a non-null pr field,
        causing the §3.3 invariant to reject it as validation_failed/blocked.
        The strict AutoDevResult.model_validate still rejects the shape
        (see test_no_op_rejects_pr); leniency applies only at the parse boundary.
        """
        p = _no_op_payload()
        p["pr"] = {
            "number": 42,
            "url": "https://github.com/x/y/pull/42",
            "auto_merge": True,
            "base": "main",
        }
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "no_op"
        assert result.pr is None
        assert result.next_actions == ["close_issue_as_completed"]

    def test_no_op_with_stray_branch_and_commits_coerced(self) -> None:
        """parse_stdout strips stray branch/commits from no_op sentinels."""
        p = _no_op_payload()
        p["branch"] = "dev/gen-327-no-op"
        p["commits"] = ["abc1234", "def5678"]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "no_op"
        assert result.branch is None
        assert result.commits == []

    def test_shipped_with_null_pr_still_fails_loudly(self) -> None:
        """Coerce logic does NOT apply to shipped; shipped+null pr still rejects."""
        p = _no_op_payload()
        p["status"] = "shipped"
        p["pr"] = None
        p["stage_reached"] = "stage5_post_create"
        p["scope"]["lines_actual"] = 10
        p["next_actions"] = ["wait_for_ci"]
        with pytest.raises(ValidationError, match="pr must be non-null"):
            AutoDevResult.model_validate(p)

    def test_stage1_pre_flight_rejects_incompatible_status(self) -> None:
        """Pre-flight exit only allows {no_op, blocked} — shipped et al are rejected.

        The `blocked` admission was added for #226 (Origin Sync block); see
        TestStage1PreFlightBlocked for the positive cases. Any other status
        at pre-flight is still a contract violation.
        """
        p = _no_op_payload()
        p["status"] = "shipped"
        p["pr"] = {
            "number": 1,
            "url": "https://github.com/x/y/pull/1",
            "auto_merge": True,
            "base": "main",
        }
        p["next_actions"] = ["wait_for_ci"]
        p["scope"]["lines_actual"] = None  # still pre-impl stage
        with pytest.raises(ValidationError, match="stage1_pre_flight"):
            AutoDevResult.model_validate(p)

    def test_lines_actual_allowed_none_at_stage1_pre_flight(self) -> None:
        """lines_actual=None is valid at stage1_pre_flight (pre-impl exit)."""
        p = _no_op_payload()
        assert p["scope"]["lines_actual"] is None
        result = AutoDevResult.model_validate(p)
        assert result.scope.lines_actual is None

    def test_lines_actual_non_null_rejected_at_stage1_pre_flight(self) -> None:
        """lines_actual non-null at stage1_pre_flight violates pre-impl invariant."""
        p = _no_op_payload()
        p["scope"]["lines_actual"] = 10
        with pytest.raises(ValidationError, match="lines_actual"):
            AutoDevResult.model_validate(p)


# ---------------------------------------------------------------------------
# no_op + stray scope.lines_actual coerce (issue #399)
# A producer bug emitted status=no_op with stage_reached=stage1_pre_flight
# carrying a non-null scope.lines_actual.  The §3.3 cross-field invariant
# rejects this, routing a legitimate no_op to validation_failed → retry cap
# → failed (session 8043fe9f re-running already-satisfied ticket #143).
# parse_stdout coerces scope.lines_actual to null for no_op sentinels where
# stage_reached is stage1_pre_flight or stage1_plan.
# ---------------------------------------------------------------------------


class TestNoOpStrayLinesActualCoerce:
    def test_no_op_stray_lines_actual_coerced_at_stage1_pre_flight(self) -> None:
        """parse_stdout coerces no_op + stray scope.lines_actual to clean no_op.

        Regression for issue #399: the exact failure mode from session 8043fe9f
        re-running already-satisfied ticket #143 — a no_op sentinel carrying a
        non-null scope.lines_actual triggered the §3.3 pre-impl invariant,
        routing to validation_failed instead of cleanly closing the issue.
        """
        p = _no_op_payload()
        p["scope"]["lines_actual"] = 42  # stray non-null value from producer
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "no_op"
        assert result.scope.lines_actual is None

    def test_no_op_stray_lines_actual_coerced_at_stage1_plan(self) -> None:
        """Coercion also fires when stage_reached is stage1_plan (pre-impl)."""
        p = _no_op_payload()
        p["stage_reached"] = "stage1_plan"
        p["scope"]["lines_actual"] = 10
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "no_op"
        assert result.scope.lines_actual is None

    def test_no_op_stray_lines_actual_coerced_via_alias(self) -> None:
        """Coercion fires when stage_reached uses a short-form alias (pre_flight)."""
        p = _no_op_payload()
        p["stage_reached"] = "pre_flight"  # alias for stage1_pre_flight
        p["scope"]["lines_actual"] = 7
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "no_op"
        assert result.scope.lines_actual is None

    def test_no_op_null_lines_actual_unchanged(self) -> None:
        """null scope.lines_actual is the correct shape — coerce must not touch it."""
        p = _no_op_payload()
        assert p["scope"]["lines_actual"] is None
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.scope.lines_actual is None

    def test_post_impl_non_null_lines_actual_not_coerced(self) -> None:
        """Coerce does not fire for post-impl stages — non-null passes through."""
        p = _no_op_payload()
        # stage2_impl is outside {stage1_pre_flight, stage1_plan}, so the
        # coerce guard does NOT fire. lines_actual=30 is valid for a post-impl
        # stage and passes through to the parsed result unchanged.
        p["stage_reached"] = "stage2_impl"
        p["scope"]["lines_actual"] = 30
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "no_op"
        assert result.scope.lines_actual == 30  # not zeroed by coerce

    def test_regression_issue_399_session_8043fe9f_payload(self) -> None:
        """Exact payload shape from session 8043fe9f that triggered the #399 bug.

        The headless re-run of #143 emitted schema_version=4, status=no_op,
        stage_reached=stage1_pre_flight with a stray non-null scope.lines_actual.
        This caused BlockedResult(reason='validation_failed') → PENDING → retry
        cap → 'failed', burning 3 sessions on already-satisfied work.
        """
        payload = {
            "schema_version": 4,
            "ticket_id": "GEN-143",
            "status": "no_op",
            "stage_reached": "stage1_pre_flight",
            "scope": {
                "tier": "small",
                "files": 0,
                "lines_estimate": 0,
                "lines_actual": 0,  # stray non-null: the producer emitted 0, not null
                "forbidden_touched": False,
            },
            "plan_source": "none",
            "branch": None,
            "worktree_path": None,
            "fork_point_sha": None,
            "commits": [],
            "pr": None,
            "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
            "health": {
                "lowest_agent_confidence": "HIGH",
                "any_incomplete_risk": False,
                "shortcuts": [],
                "recommendation": "PROCEED",
                "downgrade_applied": False,
                "fix_loop_escalated": False,
            },
            "friction_highlights": [],
            "blocker": None,
            "next_actions": ["close_issue_as_completed"],
        }
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, AutoDevResult), (
            f"Expected AutoDevResult, got BlockedResult: {result}"
        )
        assert result.status == "no_op"
        assert result.stage_reached == "stage1_pre_flight"
        assert result.scope.lines_actual is None


# ---------------------------------------------------------------------------
# Issue #416 — pre-impl blocked sentinels with null tier/confidence
# scope.tier and health.lowest_agent_confidence are Optional for pre-impl exits.
# When auto-dev exits before scope classification (Stage 0/1), these are
# legitimately null, but the model previously rejected them with validation_failed.
# ---------------------------------------------------------------------------


class TestPreImplNullTierAndConfidence:
    """scope.tier and health.lowest_agent_confidence are Optional for pre-impl exits.

    Issue #416: pre-impl blocked sentinels legitimately carry null tier/confidence
    (no scope was classified). Previously these failed as validation_failed.
    """

    def test_pre_impl_blocked_null_tier_and_confidence_parses(self) -> None:
        """blocked at stage1_plan with null tier + confidence parses cleanly."""
        p = _blocked_payload()
        p["stage_reached"] = "stage1_plan"
        p["scope"]["tier"] = None
        p["scope"]["lines_actual"] = None
        p["health"]["lowest_agent_confidence"] = None
        p["branch"] = None
        p["worktree_path"] = None
        p["fork_point_sha"] = None
        p["commits"] = []
        result = AutoDevResult.model_validate(p)
        assert result.scope.tier is None
        assert result.health.lowest_agent_confidence is None

    def test_pre_impl_ambiguities_null_tier_and_confidence_parses(self) -> None:
        """ambiguities_pending_resolution with null tier/confidence parses."""
        p = _ambiguities_pending_payload()
        p["scope"]["tier"] = None
        result = AutoDevResult.model_validate(p)
        assert result.scope.tier is None

    def test_post_impl_null_tier_rejected(self) -> None:
        """scope.tier must be non-null at post-impl stages (stage2_impl+)."""
        p = _blocked_payload()  # stage2_impl
        p["scope"]["tier"] = None
        with pytest.raises(ValidationError, match=r"scope\.tier"):
            AutoDevResult.model_validate(p)

    def test_post_impl_null_confidence_rejected(self) -> None:
        """lowest_agent_confidence must be non-null at post-impl stages."""
        p = _blocked_payload()  # stage2_impl
        p["health"]["lowest_agent_confidence"] = None
        with pytest.raises(ValidationError, match="lowest_agent_confidence"):
            AutoDevResult.model_validate(p)

    def test_regression_gc22_pre_impl_blocked_payload(self) -> None:
        """Regression: gc#22 shape that triggered validation_failed on valid blocked."""
        payload = {
            "schema_version": 4,
            "ticket_id": "22",
            "status": "blocked",
            "stage_reached": "stage1_plan",
            "scope": {
                "tier": None,
                "files": 0,
                "lines_estimate": 0,
                "lines_actual": None,
                "forbidden_touched": False,
            },
            "plan_source": "none",
            "branch": None,
            "worktree_path": None,
            "fork_point_sha": None,
            "commits": [],
            "pr": None,
            "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
            "health": {
                "lowest_agent_confidence": None,
                "any_incomplete_risk": False,
                "shortcuts": [],
                "recommendation": "EXIT_FOR_HUMAN_REVIEW",
                "downgrade_applied": False,
                "fix_loop_escalated": False,
            },
            "friction_highlights": [],
            "blocker": {
                "stage": "stage1_plan",
                "reason": "plan_unsound",
                "details": "plan direction contradicts architecture",
            },
            "next_actions": [],
        }
        sentinel = f"<<<AUTO_DEV_RESULT\n{json.dumps(payload)}\nAUTO_DEV_RESULT>>>"
        result = parse_stdout(sentinel)
        assert isinstance(result, AutoDevResult), (
            f"Expected AutoDevResult, got {result}"
        )
        assert result.status == "blocked"
        assert result.scope.tier is None
        assert result.health.lowest_agent_confidence is None


class TestShippedWaitForCiInject:
    """parse_stdout injects wait_for_ci for shipped sentinels missing it.

    Issue #417: an already-auto-merged PR legitimately omits wait_for_ci.
    """

    def test_parse_stdout_shipped_missing_wait_for_ci_injected(self) -> None:
        """parse_stdout injects wait_for_ci when shipped + empty next_actions."""
        p = _shipped_payload()
        p["next_actions"] = []
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "shipped"
        assert "wait_for_ci" in result.next_actions

    def test_strict_model_validate_shipped_missing_wait_for_ci_still_rejects(
        self,
    ) -> None:
        """Strict model_validate still rejects shipped without wait_for_ci."""
        p = _shipped_payload()
        p["next_actions"] = []
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_parse_stdout_shipped_with_wait_for_ci_not_duplicated(self) -> None:
        """wait_for_ci already present must not be duplicated."""
        p = _shipped_payload()
        assert "wait_for_ci" in p["next_actions"]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.next_actions.count("wait_for_ci") == 1


class TestPreImplLinesActualZeroCoerce:
    """parse_stdout coerces lines_actual=0 to None at pre-impl stages (all statuses).

    Issue #416: workers emit lines_actual=0 instead of null at pre-impl stages.
    """

    def test_blocked_stage1_plan_lines_actual_zero_coerced(self) -> None:
        """Regression: #411 fanout — ambiguities_pending with lines_actual=0."""
        payload = {
            "schema_version": 4,
            "ticket_id": "411",
            "status": "ambiguities_pending_resolution",
            "stage_reached": "stage1_plan",
            "scope": {
                "tier": "small",
                "files": 2,
                "lines_estimate": 80,
                "lines_actual": 0,
                "forbidden_touched": False,
            },
            "plan_source": "github_issue_existing",
            "branch": None,
            "worktree_path": None,
            "fork_point_sha": None,
            "commits": [],
            "pr": None,
            "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
            "health": {
                "lowest_agent_confidence": "HIGH",
                "any_incomplete_risk": False,
                "shortcuts": [],
                "recommendation": "PROCEED",
                "downgrade_applied": False,
                "fix_loop_escalated": False,
            },
            "friction_highlights": [],
            "blocker": None,
            "ambiguities": [{"question": "Should this be closed-enum?"}],
            "premises": [],
            "next_actions": ["user_resolve_ambiguities"],
        }
        sentinel = f"<<<AUTO_DEV_RESULT\n{json.dumps(payload)}\nAUTO_DEV_RESULT>>>"
        result = parse_stdout(sentinel)
        assert isinstance(result, AutoDevResult), (
            f"Expected AutoDevResult, got {result}"
        )
        assert result.status == "ambiguities_pending_resolution"
        assert result.scope.lines_actual is None

    def test_pre_impl_lines_actual_nonzero_still_rejects(self) -> None:
        """lines_actual=50 at stage1_plan → BlockedResult (hard error)."""
        p = _ambiguities_pending_payload()
        p["scope"]["lines_actual"] = 50
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, BlockedResult)

    def test_post_impl_lines_actual_zero_not_coerced(self) -> None:
        """lines_actual=0 at stage2_impl is NOT coerced — post-impl, passes as-is."""
        p = _blocked_payload()  # stage2_impl
        p["scope"]["lines_actual"] = 0  # 0 at post-impl is valid (just zero lines)
        result = parse_stdout(_wrap_sentinel(p))
        # Either parses or fails, but NOT because of the pre-impl coerce
        # (the coerce guard should not fire at stage2_impl)
        # In fact lines_actual=0 is valid at post-impl (non-null, just zero changed)
        assert isinstance(result, AutoDevResult)
        assert result.scope.lines_actual == 0


# ---------------------------------------------------------------------------
# blocked + stray next_actions coerce (issue #371 — follow-up to #367/#370)
# A producer bug emits status=blocked alongside next_actions=['redispatch_ticket']
# (or other non-user-directed verbs). The §4.3 terminal-reject invariant then
# rejects the whole sentinel as validation_failed, masking the real blocker.
# parse_stdout coerces by dropping next_actions and preserving the blocker.
# Two exempt shapes are NOT coerced: pre-flight blocked and user-directed blocked.
# ---------------------------------------------------------------------------


class TestBlockedWithStrayNextActionsCoerce:
    def test_blocked_with_stray_next_actions_coerced(self) -> None:
        """parse_stdout coerces blocked+stray next_actions to clean blocked.

        Regression for issue #371: the exact failure mode from #367's first
        attempt — worker emitted blocked+next_actions=['redispatch_ticket'],
        causing validation_failed and masking the underlying impl_failed blocker.
        """
        p = _blocked_payload()
        p["next_actions"] = ["redispatch_ticket"]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "blocked"
        assert result.next_actions == []

    def test_blocked_coerce_preserves_blocker(self) -> None:
        """Coercing stray next_actions must preserve the original blocker intact."""
        p = _blocked_payload()
        p["next_actions"] = ["redispatch_ticket"]
        p["blocker"]["retry_eligible"] = True
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.blocker is not None
        assert result.blocker.reason == "impl_failed"
        assert result.blocker.retry_eligible is True

    def test_blocked_strict_construction_still_rejects_stray_next_actions(
        self,
    ) -> None:
        """Strict AutoDevResult.model_validate still rejects blocked+next_actions."""
        p = _blocked_payload()
        p["next_actions"] = ["redispatch_ticket"]
        with pytest.raises(ValidationError, match="next_actions must be empty"):
            AutoDevResult.model_validate(p)

    def test_blocked_pre_flight_not_coerced(self) -> None:
        """Pre-flight blocked with sync_local_main is NOT coerced (legitimate shape)."""
        p = _blocked_payload()
        p["status"] = "blocked"
        p["stage_reached"] = "stage1_pre_flight"
        p["next_actions"] = ["sync_local_main"]
        p["scope"]["lines_actual"] = None
        p["branch"] = None
        p["worktree_path"] = None
        p["fork_point_sha"] = None
        p["commits"] = []
        p["blocker"]["stage"] = "stage1_pre_flight"
        p["blocker"]["reason"] = "local_main_diverged_from_origin"
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "blocked"
        assert result.next_actions == ["sync_local_main"]

    def test_blocked_user_directed_not_coerced(self) -> None:
        """User-directed blocked (user_resolve_ prefix) is NOT coerced."""
        p = _blocked_payload()
        p["next_actions"] = ["user_resolve_ambiguity"]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "blocked"
        assert result.next_actions == ["user_resolve_ambiguity"]


# ---------------------------------------------------------------------------
# stage1_pre_flight + blocked (added per #226 — Origin Sync block emits this
# combo legitimately; the consumer previously rejected it as a §4.3 violation,
# so every Origin-Sync-blocked sentinel became validation_failed). When status
# is blocked at pre-flight, next_actions is constrained to retry/escalation
# verbs rather than empty (which is required for the generic terminal-reject
# `blocked` shape at later stages).
# ---------------------------------------------------------------------------


def _pre_flight_blocked_payload() -> dict[str, Any]:
    """Origin-Sync-shaped sentinel: stage1_pre_flight + blocked + sync_local_main.

    Matches the producer's emit shape from commit 97c92b3 (cf #178). The
    blocker.reason is open-enum (§4.2) — `origin_sync_required` is the
    canonical value but any string is allowed.
    """
    return {
        "schema_version": 3,
        "ticket_id": "GEN-pre-flight-blocked",
        "status": "blocked",
        "stage_reached": "stage1_pre_flight",
        "scope": {
            "tier": "small",
            "files": 0,
            "lines_estimate": 0,
            "lines_actual": None,
            "forbidden_touched": False,
        },
        "plan_source": "none",
        "branch": None,
        "worktree_path": None,
        "fork_point_sha": None,
        "commits": [],
        "pr": None,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "HIGH",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "EXIT_FOR_HUMAN_REVIEW",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": {
            "stage": "stage1_pre_flight",
            "reason": "origin_sync_required",
            "details": "local main behind origin/main; sync before dispatch",
        },
        "next_actions": ["sync_local_main"],
    }


class TestStage1PreFlightBlocked:
    def test_origin_sync_shaped_sentinel_parses_cleanly(self) -> None:
        """The exact shape the producer emits for Origin Sync block (#226)."""
        p = _pre_flight_blocked_payload()
        result = AutoDevResult.model_validate(p)
        assert result.status == "blocked"
        assert result.stage_reached == "stage1_pre_flight"
        assert result.next_actions == ["sync_local_main"]
        assert result.blocker is not None
        assert result.blocker.reason == "origin_sync_required"

    def test_manual_intervention_next_action_allowed(self) -> None:
        """Escalation path: blocker that needs human action, not retry."""
        p = _pre_flight_blocked_payload()
        p["next_actions"] = ["manual_intervention"]
        result = AutoDevResult.model_validate(p)
        assert result.next_actions == ["manual_intervention"]

    def test_empty_next_actions_rejected_when_blocked_at_pre_flight(self) -> None:
        """Pre-flight blocked must signal a recovery path — empty list is a bug.

        A producer emitting `blocked` with no next_actions at pre-flight
        gives the orchestrator nothing to route on. Force the producer to
        emit at least one of the allowed verbs.
        """
        p = _pre_flight_blocked_payload()
        p["next_actions"] = []
        with pytest.raises(ValidationError, match="next_actions"):
            AutoDevResult.model_validate(p)

    def test_invalid_next_action_rejected_at_pre_flight_blocked(self) -> None:
        """next_actions for pre-flight blocked is a closed set, not free-form.

        ``wait_for_ci`` would short-circuit on the earlier §4.3 ``wait_for_ci
        iff shipped`` rule, so use a verb that only the pre-flight closed-set
        check can reject. Asserts the rejection message points at the
        closed-set so we know the right branch fired.
        """
        p = _pre_flight_blocked_payload()
        p["next_actions"] = ["close_issue_as_completed"]  # valid for no_op, not blocked
        with pytest.raises(ValidationError, match="expected subset of"):
            AutoDevResult.model_validate(p)

    def test_mixed_valid_and_invalid_next_actions_rejected(self) -> None:
        """If any entry is outside the allowed set, the whole list is invalid.

        Producer must emit a pure list of allowed verbs — partial validity
        doesn't pass.
        """
        p = _pre_flight_blocked_payload()
        p["next_actions"] = ["sync_local_main", "free_text_recovery"]
        with pytest.raises(ValidationError, match="free_text_recovery"):
            AutoDevResult.model_validate(p)

    def test_pre_flight_blocked_through_parse_stdout(self) -> None:
        """End-to-end: a captured sentinel block round-trips via parse_stdout.

        The wrapper path (`_parse_sentinel_from_transcript` in signal_stop)
        uses parse_stdout, so the round-trip must succeed without falling
        into the BlockedResult fail-open path.
        """
        p = _pre_flight_blocked_payload()
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "blocked"
        assert result.stage_reached == "stage1_pre_flight"

    def test_blocked_at_later_stage_still_requires_empty_next_actions(self) -> None:
        """Regression: non-user-directed next_actions still rejected at stage2_impl.

        A `blocked` exit at stage2_impl with `sync_local_main` (a pre-flight
        recovery verb, not a user-directed prefix) must still fail — widening
        for pre-flight and for user-directed actions must NOT carry over here.
        """
        p = _blocked_payload()  # blocked at stage2_impl
        p["next_actions"] = ["sync_local_main"]
        with pytest.raises(ValidationError, match="next_actions"):
            AutoDevResult.model_validate(p)


# ---------------------------------------------------------------------------
# blocked + user-directed next_actions (issue #328 — schema must accept
# `status=blocked` payloads whose next_actions all start with a user_*
# prefix, so _is_paused_for_user_input can be tested against real instances).
# ---------------------------------------------------------------------------


def _user_directed_blocked_payload(next_actions: list[str]) -> dict[str, Any]:
    """blocked at stage2_impl with user-directed next_actions."""
    return {
        "schema_version": 4,
        "ticket_id": "GEN-user-blocked",
        "status": "blocked",
        "stage_reached": "stage2_impl",
        "scope": {
            "tier": "small",
            "files": 1,
            "lines_estimate": 10,
            "lines_actual": 5,
            "forbidden_touched": False,
        },
        "plan_source": "generated",
        "branch": "auto-dev/GEN-user-blocked",
        "commits": [],
        "pr": None,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "HIGH",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "PROCEED",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": {
            "stage": "stage2_impl",
            "reason": "awaiting_user_input",
            "details": "blocked pending user action",
        },
        "next_actions": next_actions,
    }


class TestBlockedWithUserDirectedNextActions:
    """Schema must accept blocked payloads whose next_actions are all user_*-prefixed.

    These payloads signal that the session is paused for human input rather
    than being a terminal-reject — _is_paused_for_user_input reads them at
    runtime. See issue #328.
    """

    def test_user_resolve_prefix_allowed(self) -> None:
        p = _user_directed_blocked_payload(["user_resolve_ambiguities"])
        result = AutoDevResult.model_validate(p)
        assert result.next_actions == ["user_resolve_ambiguities"]

    def test_user_decide_prefix_allowed(self) -> None:
        p = _user_directed_blocked_payload(["user_decide_approach"])
        result = AutoDevResult.model_validate(p)
        assert result.next_actions == ["user_decide_approach"]

    def test_user_verify_prefix_allowed(self) -> None:
        p = _user_directed_blocked_payload(["user_verify_something"])
        result = AutoDevResult.model_validate(p)
        assert result.next_actions == ["user_verify_something"]

    def test_mixed_user_directed_prefixes_allowed(self) -> None:
        """Multiple user_* entries in next_actions are all valid."""
        p = _user_directed_blocked_payload(
            ["user_resolve_ambiguities", "user_verify_premises"]
        )
        result = AutoDevResult.model_validate(p)
        assert len(result.next_actions) == 2

    def test_non_user_prefix_still_rejected(self) -> None:
        """A non-user-directed action mixed with user_* must still fail."""
        p = _user_directed_blocked_payload(
            ["user_resolve_ambiguities", "sync_local_main"]
        )
        with pytest.raises(ValidationError, match="next_actions"):
            AutoDevResult.model_validate(p)

    def test_empty_next_actions_still_valid_for_blocked(self) -> None:
        """Generic terminal-reject blocked shape (empty next_actions) unchanged."""
        p = _user_directed_blocked_payload([])
        result = AutoDevResult.model_validate(p)
        assert result.next_actions == []


# ---------------------------------------------------------------------------
# plan_source="github_issue_existing" (added per #190 — producer-side rename
# of "linear_existing" for GitHub-sourced runs; treated identically).
# ---------------------------------------------------------------------------


class TestPlanSourceGitHubIssueExisting:
    def test_shipped_run_with_github_issue_existing_parses(self) -> None:
        """A real shipped payload (#149 captured) emitted under v2."""
        p = _shipped_payload()
        p["schema_version"] = 2
        p["plan_source"] = "github_issue_existing"
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.plan_source == "github_issue_existing"
        assert result.status == "shipped"
        assert result.schema_version == 2

    def test_no_op_run_with_github_issue_existing_parses(self) -> None:
        """A pre-flight no_op payload (#136 captured) with the GitHub plan_source."""
        p = _no_op_payload()
        p["schema_version"] = 2
        p["plan_source"] = "github_issue_existing"
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.plan_source == "github_issue_existing"
        assert result.status == "no_op"


class TestV4StatusPromotion:
    def test_ambiguities_pending_parses_at_v4(self) -> None:
        result = parse_stdout(_wrap_sentinel(_ambiguities_pending_payload()))
        assert isinstance(result, AutoDevResult)
        assert result.status == "ambiguities_pending_resolution"
        assert result.schema_version == 4

    def test_premises_pending_parses_at_v4(self) -> None:
        result = parse_stdout(_wrap_sentinel(_premises_pending_payload()))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert result.schema_version == 4

    def test_ambiguities_pending_accepted_at_v2(self) -> None:
        """ambiguities_pending_resolution parses at schema_version=2.

        Rollout exception: producer emits v2 today (issue #316).
        """
        payload = {**_ambiguities_pending_payload(), "schema_version": 2}
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, AutoDevResult)
        assert result.status == "ambiguities_pending_resolution"

    def test_premises_pending_accepted_at_v2(self) -> None:
        """premises_pending_verification parses at schema_version=2.

        Rollout exception: producer emits v2 today (issue #316).
        """
        payload = {**_premises_pending_payload(), "schema_version": 2}
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"

    def test_ambiguities_pending_accepted_at_v3(self) -> None:
        """ambiguities_pending_resolution parses at schema_version=3.

        Rollout exception: accept under v3 as well (issue #316).
        """
        payload = {**_ambiguities_pending_payload(), "schema_version": 3}
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, AutoDevResult)
        assert result.status == "ambiguities_pending_resolution"

    def test_premises_pending_accepted_at_v3(self) -> None:
        """premises_pending_verification parses at schema_version=3.

        Rollout exception: accept under v3 as well (issue #316).
        """
        payload = {**_premises_pending_payload(), "schema_version": 3}
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"

    def test_v4_schema_accepted(self) -> None:
        p = _ambiguities_pending_payload()
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.schema_version == 4

    def test_max_plus_one_schema_parsed_best_effort(self) -> None:
        # max+1: one-version look-ahead tolerance (issue #395).
        p = _ambiguities_pending_payload()
        p["schema_version"] = max(SUPPORTED_SCHEMA_VERSIONS) + 1
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "ambiguities_pending_resolution"
        assert result.schema_version == max(SUPPORTED_SCHEMA_VERSIONS)

    def test_max_plus_two_schema_rejected(self) -> None:
        # max+2: still rejected per §6(4).
        p = _ambiguities_pending_payload()
        p["schema_version"] = max(SUPPORTED_SCHEMA_VERSIONS) + 2
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "schema_version_unsupported"

    # A5 — empty arrays rejected via cross-field validator
    def test_empty_ambiguities_rejected(self) -> None:
        p = _ambiguities_pending_payload()
        p["ambiguities"] = []
        with pytest.raises(ValidationError, match="ambiguities"):
            AutoDevResult.model_validate(p)

    def test_empty_premises_rejected(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = []
        with pytest.raises(ValidationError, match="premises"):
            AutoDevResult.model_validate(p)

    # A2 — next_actions must be non-empty
    def test_ambiguities_empty_next_actions_rejected(self) -> None:
        p = _ambiguities_pending_payload()
        p["next_actions"] = []
        with pytest.raises(ValidationError, match="next_actions"):
            AutoDevResult.model_validate(p)

    def test_premises_empty_next_actions_rejected(self) -> None:
        p = _premises_pending_payload()
        p["next_actions"] = []
        with pytest.raises(ValidationError, match="next_actions"):
            AutoDevResult.model_validate(p)

    # A4 — pre-branch status: branch must be null
    def test_ambiguities_rejects_branch(self) -> None:
        p = _ambiguities_pending_payload()
        p["branch"] = "dev/sneak"
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_premises_rejects_branch(self) -> None:
        p = _premises_pending_payload()
        p["branch"] = "dev/sneak"
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    # A4 — lines_actual must be null (pre-impl exit)
    def test_ambiguities_rejects_lines_actual(self) -> None:
        p = _ambiguities_pending_payload()
        p["scope"]["lines_actual"] = 50
        with pytest.raises(ValidationError, match="lines_actual"):
            AutoDevResult.model_validate(p)

    def test_premises_rejects_lines_actual(self) -> None:
        p = _premises_pending_payload()
        p["scope"]["lines_actual"] = 30
        with pytest.raises(ValidationError, match="lines_actual"):
            AutoDevResult.model_validate(p)

    # A3 — entry fields are all optional (best-effort)
    def test_ambiguities_entry_with_minimal_keys_accepted(self) -> None:
        p = _ambiguities_pending_payload()
        p["ambiguities"] = [{"question": "only question provided"}]
        result = AutoDevResult.model_validate(p)
        assert len(result.ambiguities) == 1

    def test_premises_entry_with_minimal_keys_accepted(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [{"claim": "minimal premise"}]
        result = AutoDevResult.model_validate(p)
        assert len(result.premises) == 1

    def test_premises_entry_with_alternate_key_shapes_accepted(self) -> None:
        # Producer uses various key names; parser must tolerate any shape
        p = _premises_pending_payload()
        p["premises"] = [
            {
                "premise": "alternate key",
                "verify_by": "read the doc",
                "verified": False,
            }
        ]
        result = AutoDevResult.model_validate(p)
        assert len(result.premises) == 1

    def test_round_trip_preserves_ambiguities(self) -> None:
        p = _ambiguities_pending_payload()
        result = AutoDevResult.model_validate(p)
        dumped = result.model_dump(mode="json")
        assert dumped["status"] == "ambiguities_pending_resolution"
        assert len(dumped["ambiguities"]) == 1

    def test_round_trip_preserves_premises(self) -> None:
        p = _premises_pending_payload()
        result = AutoDevResult.model_validate(p)
        dumped = result.model_dump(mode="json")
        assert dumped["status"] == "premises_pending_verification"
        assert len(dumped["premises"]) == 1

    def test_existing_statuses_unaffected_by_v4_addition(self) -> None:
        # Regression guard: shipped (v1 payload) still parses under v4-aware parser
        p = _shipped_payload()
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "shipped"


class TestStageReachedAliases:
    """Short-form stage_reached aliases from the producer map to full-form values.

    Issue #292: producer occasionally emits resume-detection substates
    (``s5_ci_pending``, ``merged``, etc.) instead of canonical full-form
    values. The ``_normalize_stage_reached`` field_validator maps them so
    otherwise-valid sentinels don't fail with ``validation_failed``.
    """

    # Each tuple: (alias, expected_canonical, payload_factory)
    # The payload_factory must return a payload whose status/scope are
    # compatible with the expected_canonical stage.
    @pytest.mark.parametrize(
        ("alias", "expected"),
        [
            # pre-flight
            ("pre_flight", "stage1_pre_flight"),
            # Stage 1 substates
            ("s1_drafting", "stage1_plan"),
            ("s1_pending_ambiguity_resolution", "stage1_plan"),
            ("s1_pending_human_approval", "stage1_plan"),
            ("s1_plan_approved", "stage1_plan"),
            # Stage 2
            ("s2_implementing", "stage2_impl"),
            # Stage 3
            ("s3_review_pending", "stage3_review"),
            ("s3_fix_loop", "stage3_review"),
            # Stage 4 / 5 (PR created or later)
            ("s4_pr_open", "stage5_post_create"),
            ("s5_ci_pending", "stage5_post_create"),
            ("s5_ci_passed", "stage5_post_create"),
            ("s5_ci_failed", "stage5_post_create"),
            ("merged", "stage5_post_create"),
        ],
    )
    def test_short_form_aliases_normalize(self, alias: str, expected: str) -> None:
        payload_for: dict[str, Any] = {
            "stage1_pre_flight": _no_op_payload(),
            "stage1_plan": _plan_pending_payload(),
            "stage2_impl": _blocked_payload(),
            "stage3_review": _review_pending_payload(),
            "stage5_post_create": _shipped_payload(),
        }
        p = payload_for[expected]
        p["stage_reached"] = alias
        result = AutoDevResult.model_validate(p)
        assert result.stage_reached == expected

    @pytest.mark.parametrize(
        ("near_miss", "expected"),
        [
            ("stage4_pr_creation", "stage4b_pr_create"),  # the #630/#748 case
            ("stage4_creation", "stage4b_pr_create"),
            ("stage5_done", "stage5_post_create"),
            ("stage2_coding", "stage2_impl"),
            ("stage3_reviewing", "stage3_review"),
        ],
    )
    def test_near_miss_stage_coerces_by_prefix(
        self, near_miss: str, expected: str
    ) -> None:
        """#748: a near-miss stage_reached within a known stage number coerces
        to that stage's canonical value (informational field) instead of failing
        the whole sentinel and discarding completed work.
        """
        p = _shipped_payload()
        p["stage_reached"] = near_miss
        result = AutoDevResult.model_validate(p)
        assert result.stage_reached == expected

    def test_non_string_stage_passes_through_to_reject(self) -> None:
        # The normalizer leaves a non-str stage_reached untouched (no crash);
        # the Literal check then rejects it.
        p = _shipped_payload()
        p["stage_reached"] = 4
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    @pytest.mark.parametrize("bad", ["stagee5", "", "stage_1", "s6_unknown", "MERGED"])
    def test_misspelled_stage_still_rejects(self, bad: str) -> None:
        # Genuine garbage with no stage<1-5> prefix still rejects (#748 coerces
        # only near-misses within a known stage number, not arbitrary strings).
        p = _shipped_payload()
        p["stage_reached"] = bad
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_full_form_values_pass_through_unchanged(self) -> None:
        # Existing canonical values must not be mangled by the normalizer
        for full_form, payload_fn in [
            ("stage1_pre_flight", _no_op_payload),
            ("stage1_plan", _plan_pending_payload),
            ("stage2_impl", _blocked_payload),
            ("stage3_review", _review_pending_payload),
            ("stage4a_merge_gate", _merge_gate_payload),
            ("stage5_post_create", _shipped_payload),
        ]:
            p = payload_fn()
            result = AutoDevResult.model_validate(p)
            assert result.stage_reached == full_form

    def test_parse_stdout_shipped_with_s5_ci_pending(self) -> None:
        # Regression for issue #292: producer emitted s5_ci_pending in a shipped
        # sentinel; the task was left PENDING despite the PR being merged.
        p = _shipped_payload()
        p["stage_reached"] = "s5_ci_pending"
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "shipped"
        assert result.stage_reached == "stage5_post_create"

    def test_parse_stdout_shipped_with_merged(self) -> None:
        p = _shipped_payload()
        p["stage_reached"] = "merged"
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.stage_reached == "stage5_post_create"


# ---------------------------------------------------------------------------
# Phase C — Agent health aggregation (#174)
# ---------------------------------------------------------------------------


class TestPhaseC:
    def test_old_payload_without_agent_health_summary_parses(self) -> None:
        """Back-compat: payloads without agent_health_summary parse cleanly."""
        p = _shipped_payload()
        assert "agent_health_summary" not in p["health"]
        result = AutoDevResult.model_validate(p)
        assert result.health.agent_health_summary == []

    def test_agent_health_summary_round_trip(self) -> None:
        p = _shipped_payload()
        p["health"]["agent_health_summary"] = [
            {"agent_id": "plan-reviewer-xyz", "confidence": "HIGH", "scope": "small"},
            {"agent_id": "impl-agent-abc", "confidence": "MEDIUM", "scope": "large"},
        ]
        result = AutoDevResult.model_validate(p)
        assert len(result.health.agent_health_summary) == 2
        assert result.health.agent_health_summary[0].agent_id == "plan-reviewer-xyz"
        assert result.health.agent_health_summary[0].confidence == "HIGH"
        assert result.health.agent_health_summary[0].scope == "small"
        assert result.health.agent_health_summary[1].agent_id == "impl-agent-abc"
        assert result.health.agent_health_summary[1].confidence == "MEDIUM"
        assert result.health.agent_health_summary[1].scope == "large"

    def test_agent_health_entry_scope_optional(self) -> None:
        """scope is optional — agents without a scope concept omit it."""
        p = _shipped_payload()
        p["health"]["agent_health_summary"] = [
            {"agent_id": "plan-reviewer-xyz", "confidence": "HIGH"},
        ]
        result = AutoDevResult.model_validate(p)
        entry = result.health.agent_health_summary[0]
        assert entry.scope is None

    def test_agent_health_entry_scope_accepts_unknown_string(self) -> None:
        """scope is a free-form string; unknown values are tolerated."""
        p = _shipped_payload()
        p["health"]["agent_health_summary"] = [
            {"agent_id": "plan-reviewer-xyz", "confidence": "HIGH", "scope": "medium"},
        ]
        result = AutoDevResult.model_validate(p)
        assert result.health.agent_health_summary[0].scope == "medium"

    def test_phase_c_on_v3_shipped_block(self) -> None:
        """Full round-trip through parse_stdout with v3 agent_health_summary."""
        p = _shipped_payload()
        p["schema_version"] = 3
        p["health"]["agent_health_summary"] = [
            {"agent_id": "impl-agent-abc", "confidence": "LOW", "scope": "small"},
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.health.agent_health_summary[0].confidence == "LOW"
        assert result.health.agent_health_summary[0].agent_id == "impl-agent-abc"


# ---------------------------------------------------------------------------
# Phase D — Pre-merge PR visibility (#174)
# ---------------------------------------------------------------------------


class TestPhaseD:
    def test_shipped_without_pr_created_still_valid(self) -> None:
        """Back-compat: pr_created absent on payloads from older producers."""
        p = _shipped_payload()
        assert "pr_created" not in p
        result = AutoDevResult.model_validate(p)
        assert result.pr_created is None

    def test_pr_created_round_trip(self) -> None:
        p = _shipped_payload()
        p["pr_created"] = {
            "number": 171,
            "url": "https://github.com/mattwwarren/claude-workspace/pull/171",
            "ci_status_at_creation": "pending",
            "auto_merge_enabled": True,
        }
        result = AutoDevResult.model_validate(p)
        assert result.pr_created is not None
        assert result.pr_created.number == 171
        assert "171" in result.pr_created.url
        assert result.pr_created.ci_status_at_creation == "pending"
        assert result.pr_created.auto_merge_enabled is True

    def test_pr_created_ci_status_at_creation_is_open_enum(self) -> None:
        """ci_status_at_creation accepts unknown strings — open-ish enum."""
        p = _shipped_payload()
        p["pr_created"] = {
            "number": 172,
            "url": "https://github.com/x/y/pull/172",
            "ci_status_at_creation": "action_required",
            "auto_merge_enabled": False,
        }
        result = AutoDevResult.model_validate(p)
        assert result.pr_created is not None
        assert result.pr_created.ci_status_at_creation == "action_required"

    def test_phase_d_on_v3_shipped_block_via_parse_stdout(self) -> None:
        p = _shipped_payload()
        p["schema_version"] = 3
        p["pr_created"] = {
            "number": 42,
            "url": "https://github.com/foo/bar/pull/42",
            "ci_status_at_creation": "passing",
            "auto_merge_enabled": True,
        }
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.pr_created is not None
        assert result.pr_created.number == 42
        assert result.pr_created.ci_status_at_creation == "passing"


# ---------------------------------------------------------------------------
# Combined Phase B + E + C + D — all four phases together (issue #174)
# ---------------------------------------------------------------------------


class TestAllPhasesBECDCombined:
    def test_all_phases_on_shipped_v3_block(self) -> None:
        """Fixture exercising all four #174 phases in a single payload."""
        p = _shipped_payload()
        p["schema_version"] = 3
        # Phase C: agent health summary
        p["health"]["agent_health_summary"] = [
            {"agent_id": "plan-reviewer-abc", "confidence": "HIGH", "scope": "small"},
            {"agent_id": "impl-agent-def", "confidence": "MEDIUM", "scope": "small"},
        ]
        # Phase D: pre-merge PR snapshot
        p["pr_created"] = {
            "number": 99,
            "url": "https://github.com/mattwwarren/claude-workspace/pull/99",
            "ci_status_at_creation": "pending",
            "auto_merge_enabled": True,
        }
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "shipped"
        # Phase C assertions
        assert len(result.health.agent_health_summary) == 2
        assert result.health.agent_health_summary[1].confidence == "MEDIUM"
        # Phase D assertions
        assert result.pr_created is not None
        assert result.pr_created.number == 99
        assert result.pr_created.ci_status_at_creation == "pending"

    def test_all_phases_on_blocked_v3_block(self) -> None:
        """Phase B+E on a blocked payload; Phase C on the health struct."""
        p = _blocked_payload()
        p["schema_version"] = 3
        # Phase B + E on the blocker
        p["blocker"].update(
            {
                "reason": "ci_timeout",
                "exception_type": "CITimeoutError",
                "message": "CI did not complete within 30 minutes",
                "recovery_hint": "Re-dispatch with a 2-minute delay",
                "retry_eligible": True,
                "retry_delay_seconds": 120,
            },
        )
        # Phase C on the health struct
        p["health"]["agent_health_summary"] = [
            {"agent_id": "impl-agent-ghi", "confidence": "LOW"},
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "blocked"
        # Phase B+E
        assert result.blocker is not None
        assert result.blocker.exception_type == "CITimeoutError"
        assert result.blocker.retry_eligible is True
        assert result.blocker.retry_delay_seconds == 120
        # Phase C
        assert result.health.agent_health_summary[0].confidence == "LOW"
        assert result.health.agent_health_summary[0].scope is None


class TestCostUsdField:
    def _make_shipped_payload(self, **extra: object) -> dict[str, object]:
        """Minimal valid shipped payload for building test AutoDevResults."""
        base: dict[str, object] = {
            "schema_version": 2,
            "ticket_id": "T-1",
            "status": "shipped",
            "stage_reached": "stage5_post_create",
            "scope": {
                "tier": "small",
                "files": 1,
                "lines_estimate": 5,
                "lines_actual": 5,
                "forbidden_touched": False,
            },
            "plan_source": "linear_existing",
            "branch": "dev/t-1",
            "worktree_path": "/tmp/wt",
            "fork_point_sha": "abc",
            "commits": ["c1"],
            "pr": {
                "number": 1,
                "url": "https://example.com",
                "auto_merge": True,
                "base": "main",
            },
            "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
            "health": {
                "lowest_agent_confidence": "HIGH",
                "any_incomplete_risk": False,
                "shortcuts": [],
                "recommendation": "PROCEED",
                "downgrade_applied": False,
                "fix_loop_escalated": False,
            },
            "friction_highlights": [],
            "blocker": None,
            "next_actions": ["wait_for_ci"],
        }
        base.update(extra)
        return base

    def test_cost_usd_defaults_to_none(self) -> None:
        payload = self._make_shipped_payload()
        result = AutoDevResult.model_validate(payload)
        assert result.cost_usd is None

    def test_cost_usd_accepts_float(self) -> None:
        payload = self._make_shipped_payload(cost_usd=1.23)
        result = AutoDevResult.model_validate(payload)
        assert result.cost_usd == 1.23

    def test_cost_usd_must_be_non_negative(self) -> None:
        payload = self._make_shipped_payload(cost_usd=-0.01)
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(payload)

    def test_cost_usd_round_trip(self) -> None:
        payload = self._make_shipped_payload(cost_usd=2.5)
        result = AutoDevResult.model_validate(payload)
        dumped = result.model_dump(mode="json")
        restored = AutoDevResult.model_validate(dumped)
        assert restored.cost_usd == 2.5


class TestResolutionConsumedField:
    """``resolution_consumed``/``resolution_evidence`` — the #1896 producer wiring.

    Duplicates a private ``_make_shipped_payload`` helper local to this class
    per this file's established per-class-private-helper convention (zero
    precedent for hoisting/sharing ``TestCostUsdField``'s copy).
    """

    def _make_shipped_payload(self, **extra: object) -> dict[str, object]:
        """Minimal valid shipped payload for building test AutoDevResults."""
        base: dict[str, object] = {
            "schema_version": 2,
            "ticket_id": "T-1",
            "status": "shipped",
            "stage_reached": "stage5_post_create",
            "scope": {
                "tier": "small",
                "files": 1,
                "lines_estimate": 5,
                "lines_actual": 5,
                "forbidden_touched": False,
            },
            "plan_source": "linear_existing",
            "branch": "dev/t-1",
            "worktree_path": "/tmp/wt",
            "fork_point_sha": "abc",
            "commits": ["c1"],
            "pr": {
                "number": 1,
                "url": "https://example.com",
                "auto_merge": True,
                "base": "main",
            },
            "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
            "health": {
                "lowest_agent_confidence": "HIGH",
                "any_incomplete_risk": False,
                "shortcuts": [],
                "recommendation": "PROCEED",
                "downgrade_applied": False,
                "fix_loop_escalated": False,
            },
            "friction_highlights": [],
            "blocker": None,
            "next_actions": ["wait_for_ci"],
        }
        base.update(extra)
        return base

    def test_resolution_consumed_defaults_to_false_and_evidence_to_none(self) -> None:
        payload = self._make_shipped_payload()
        result = AutoDevResult.model_validate(payload)
        assert result.resolution_consumed is False
        assert result.resolution_evidence is None

    def test_resolution_consumed_true_with_valid_evidence_round_trips(self) -> None:
        payload = self._make_shipped_payload(
            resolution_consumed=True,
            resolution_evidence={"comment_id": "123", "items": ["R1"]},
        )
        result = AutoDevResult.model_validate(payload)
        assert result.resolution_consumed is True
        assert result.resolution_evidence == {"comment_id": "123", "items": ["R1"]}

        dumped = result.model_dump(mode="json")
        restored = AutoDevResult.model_validate(dumped)
        assert restored.resolution_consumed is True
        assert restored.resolution_evidence == {"comment_id": "123", "items": ["R1"]}

    def test_resolution_consumed_rejects_string_true(self) -> None:
        payload = self._make_shipped_payload(resolution_consumed="true")
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(payload)

    def test_resolution_consumed_rejects_int_one(self) -> None:
        payload = self._make_shipped_payload(resolution_consumed=1)
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(payload)

    def test_resolution_evidence_missing_comment_id_is_rejected(self) -> None:
        payload = self._make_shipped_payload(
            resolution_consumed=True,
            resolution_evidence={"items": ["R1"]},
        )
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(payload)

    def test_resolution_evidence_empty_items_is_rejected(self) -> None:
        payload = self._make_shipped_payload(
            resolution_consumed=True,
            resolution_evidence={"comment_id": "123", "items": []},
        )
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(payload)

    def test_resolution_evidence_without_resolution_consumed_key_is_still_schema_valid(
        self,
    ) -> None:
        payload = self._make_shipped_payload(
            resolution_evidence={"comment_id": "123", "items": ["R1"]},
        )
        result = AutoDevResult.model_validate(payload)
        assert result.resolution_consumed is False
        assert result.resolution_evidence == {"comment_id": "123", "items": ["R1"]}

    def test_omitting_both_keys_entirely_stays_schema_valid(self) -> None:
        payload = self._make_shipped_payload()
        assert "resolution_consumed" not in payload
        assert "resolution_evidence" not in payload
        result = AutoDevResult.model_validate(payload)
        assert result.resolution_consumed is False
        assert result.resolution_evidence is None

    def test_blocked_status_with_resolution_consumed_round_trips(self) -> None:
        """Schema-level twin of productivity's status-agnostic blocked test.

        ``status="blocked"`` (the shape a plan-stage cap/stub-check hard-exit
        sentinel carries) round-trips ``resolution_consumed=True`` with valid
        ``resolution_evidence`` without a validation error. Generic
        regression-lock on the schema's status-agnostic validation for these
        two keys — independent of which markdown exit actually emits them;
        the cap/stub hard-exits do not, per the operator's #2154 review
        disposition (see ``auto-dev-plan.md``'s emission rule).

        Builds on the file's existing ``_blocked_payload`` fixture (module
        scope, above) rather than a second hand-built dict — mutated to the
        plan-stage cap-exhaustion shape and the two resolution keys added.
        """
        payload = _blocked_payload(blocker_reason="ambiguity_scan_unconverged")
        payload.update(
            schema_version=4,
            stage_reached="stage1_plan",
            plan_source="generated",
            branch=None,
            worktree_path="/tmp/wt",
            fork_point_sha=None,
            commits=[],
            friction_highlights=[],
            resolution_consumed=True,
            resolution_evidence={"comment_id": "123", "items": ["A2"]},
        )
        payload["scope"] = {
            "tier": None,
            "files": 3,
            "lines_estimate": 40,
            "lines_actual": None,
            "forbidden_touched": False,
        }
        payload["health"] = {
            "lowest_agent_confidence": None,
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "EXIT_FOR_HUMAN_REVIEW",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        }
        payload["blocker"] = {
            "stage": "stage1_plan",
            "reason": "ambiguity_scan_unconverged",
            "details": "A2 still open after 2 rounds",
            "retry_eligible": True,
        }
        result = AutoDevResult.model_validate(payload)
        assert result.resolution_consumed is True
        assert result.resolution_evidence == {"comment_id": "123", "items": ["A2"]}

        dumped = result.model_dump(mode="json")
        restored = AutoDevResult.model_validate(dumped)
        assert restored.resolution_consumed is True
        assert restored.resolution_evidence == {"comment_id": "123", "items": ["A2"]}


# ---------------------------------------------------------------------------
# Issue #430 — coerce legitimate-but-sparse sentinels
#
# Case 1: ambiguities_pending_resolution with empty ambiguities (omitted key →
# []) and premises_pending_verification with empty premises both hard-fail.
# Accept empty with a warning; don't fail.
# ---------------------------------------------------------------------------


class TestCase1EmptyAmbiguitiesAndPremisesCoerce:
    """parse_stdout coerces sparse v4 sentinels with empty ambiguities/premises.

    A producer that emits ambiguities_pending_resolution without the
    `ambiguities` key (omitted → defaults to []) previously hit the
    §4.4 A5 invariant and became validation_failed -> retry x3 -> FAILED.
    Same for premises_pending_verification + missing premises.

    Strict AutoDevResult.model_validate still rejects the shape (negative
    tests below); leniency applies only at the parse boundary.
    """

    def _ambiguities_empty_payload(self) -> dict[str, Any]:
        p = _ambiguities_pending_payload()
        p["ambiguities"] = []  # omitted key defaults to []
        return p

    def _premises_empty_payload(self) -> dict[str, Any]:
        p = _premises_pending_payload()
        p["premises"] = []  # omitted key defaults to []
        return p

    @pytest.mark.parametrize(
        ("payload_fn", "expected_status"),
        [
            (
                lambda: {**_ambiguities_pending_payload(), "ambiguities": []},
                "ambiguities_pending_resolution",
            ),
            (
                lambda: {**_premises_pending_payload(), "premises": []},
                "premises_pending_verification",
            ),
        ],
    )
    def test_empty_array_coerced_to_parse_success(
        self, payload_fn: Any, expected_status: str
    ) -> None:
        """parse_stdout accepts sparse sentinels with empty ambiguities/premises."""
        result = parse_stdout(_wrap_sentinel(payload_fn()))
        assert isinstance(result, AutoDevResult)
        assert result.status == expected_status

    def test_empty_ambiguities_strict_still_rejects(self) -> None:
        """Strict model_validate still rejects empty ambiguities (negative test)."""
        p = _ambiguities_pending_payload()
        p["ambiguities"] = []
        with pytest.raises(ValidationError, match="ambiguities"):
            AutoDevResult.model_validate(p)

    def test_empty_premises_strict_still_rejects(self) -> None:
        """Strict model_validate still rejects empty premises (negative test)."""
        p = _premises_pending_payload()
        p["premises"] = []
        with pytest.raises(ValidationError, match="premises"):
            AutoDevResult.model_validate(p)

    def test_non_empty_ambiguities_unchanged(self) -> None:
        """Coerce must not touch non-empty ambiguities arrays."""
        result = parse_stdout(_wrap_sentinel(_ambiguities_pending_payload()))
        assert isinstance(result, AutoDevResult)
        assert len(result.ambiguities) == 1

    def test_non_empty_premises_unchanged(self) -> None:
        """Coerce must not touch non-empty premises arrays."""
        result = parse_stdout(_wrap_sentinel(_premises_pending_payload()))
        assert isinstance(result, AutoDevResult)
        assert len(result.premises) == 1

    def test_missing_ambiguities_key_same_as_empty(self) -> None:
        """Omitting the ambiguities key entirely (omit → []) also parses."""
        p = _ambiguities_pending_payload()
        del p["ambiguities"]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "ambiguities_pending_resolution"

    def test_missing_premises_key_same_as_empty(self) -> None:
        """Omitting the premises key entirely (omit → []) also parses."""
        p = _premises_pending_payload()
        del p["premises"]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"


# ---------------------------------------------------------------------------
# Issue #953 — empty-question ambiguity items ({question: null, ...}) must be
# rejected: dropped at the parse boundary, and if none survive, coerced to a
# labeled synthetic placeholder that parks the ticket visibly as a producer
# glitch. Strict model_validate rejects any residual empty-question item.
# ---------------------------------------------------------------------------


class TestCase953EmptyQuestionAmbiguitiesRejected:
    """Empty-question ambiguity items are filtered / rejected (issue #953).

    The producer twice emitted an ambiguities array containing a single
    fully-empty item ({question: null, plan_assumption: null,
    alternatives: null}). The sentinel validated and the ticket parked with
    nothing for the operator to answer. The parse boundary now drops such
    items; if none remain, a labeled placeholder is injected so the park is
    visibly a producer glitch. Strict model_validate rejects the raw shape.
    """

    def test_exact_regression_payload_parks_with_labeled_placeholder(self) -> None:
        """R6a: the exact regression payload parses to a labeled placeholder."""
        p = _ambiguities_pending_payload()
        p["ambiguities"] = [
            {"question": None, "plan_assumption": None, "alternatives": None}
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "ambiguities_pending_resolution"
        assert len(result.ambiguities) == 1
        assert (
            result.ambiguities[0]["question"] == _AMBIGUITY_GLITCH_PLACEHOLDER_QUESTION
        )

    def test_exact_regression_payload_strict_rejects(self) -> None:
        """R6b: strict model_validate rejects the same raw empty-question shape."""
        p = _ambiguities_pending_payload()
        p["ambiguities"] = [
            {"question": None, "plan_assumption": None, "alternatives": None}
        ]
        with pytest.raises(ValidationError, match="question"):
            AutoDevResult.model_validate(p)

    def test_mixed_valid_and_empty_filters_to_valid_only(self) -> None:
        """R6c: a mix of valid + empty items filters down to the valid ones."""
        p = _ambiguities_pending_payload()
        p["ambiguities"] = [
            {"question": "real one?", "plan_assumption": "x"},
            {"question": None, "plan_assumption": None, "alternatives": None},
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert len(result.ambiguities) == 1
        assert result.ambiguities[0]["question"] == "real one?"

    def test_whitespace_only_question_strict_rejects(self) -> None:
        """R6d: a whitespace-only question is rejected by strict model_validate."""
        p = _ambiguities_pending_payload()
        p["ambiguities"] = [{"question": "   "}]
        with pytest.raises(ValidationError, match="question"):
            AutoDevResult.model_validate(p)

    def test_whitespace_only_question_filtered_at_parse_boundary(self) -> None:
        """R6d: a whitespace-only question is filtered → labeled placeholder park."""
        p = _ambiguities_pending_payload()
        p["ambiguities"] = [{"question": "   "}]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "ambiguities_pending_resolution"
        assert len(result.ambiguities) == 1
        assert (
            result.ambiguities[0]["question"] == _AMBIGUITY_GLITCH_PLACEHOLDER_QUESTION
        )

    def test_placeholder_passes_strict_validation(self) -> None:
        """R6e: the injected placeholder question passes strict model_validate."""
        p = _ambiguities_pending_payload()
        p["ambiguities"] = [{"question": _AMBIGUITY_GLITCH_PLACEHOLDER_QUESTION}]
        result = AutoDevResult.model_validate(p)
        assert len(result.ambiguities) == 1

    def test_non_dict_item_survives_filter_and_fails_loudly(self) -> None:
        """R8c: a non-dict item is left in place and fails strict validation."""
        p = _ambiguities_pending_payload()
        p["ambiguities"] = ["not-a-dict", {"question": "real?"}]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == BLOCKER_REASON_VALIDATION_FAILED

    def test_all_valid_list_untouched(self) -> None:
        """No-op branch: an all-valid ambiguities list is left unchanged."""
        result = parse_stdout(_wrap_sentinel(_ambiguities_pending_payload()))
        assert isinstance(result, AutoDevResult)
        assert len(result.ambiguities) == 1

    def test_validator_message_names_offending_index(self) -> None:
        """Field validator names the offending index in its error message."""
        p = _ambiguities_pending_payload()
        p["ambiguities"] = [
            {"question": None, "plan_assumption": None, "alternatives": None}
        ]
        with pytest.raises(ValidationError, match=r"ambiguities\[0\]"):
            AutoDevResult.model_validate(p)


# ---------------------------------------------------------------------------
# Issue #962 — empty-claim/premise premise items ({claim: null, ...}, or a
# `{}` item), sibling of #953 for `premises`. Alternate key shapes (`claim` vs
# `premise`) are both accepted; an item must carry non-empty, non-whitespace
# text under one of them. Dropped at the parse boundary, and if none survive,
# coerced to a labeled synthetic placeholder that parks the ticket visibly as
# a producer glitch. Strict model_validate rejects any residual empty item.
# ---------------------------------------------------------------------------


class TestCase962EmptyClaimPremisesRejected:
    """Empty-claim/premise premise items are filtered / rejected (issue #962).

    Sibling of #953: a producer can emit a premises array containing a single
    fully-empty item (e.g. {}), and the sentinel would validate with nothing
    for the operator to verify. The parse boundary now drops such items; if
    none remain, a labeled placeholder is injected so the park is visibly a
    producer glitch. Strict model_validate rejects the raw shape.
    """

    def test_exact_regression_payload_parks_with_labeled_placeholder(self) -> None:
        """The exact regression payload ({}) parses to a labeled placeholder."""
        p = _premises_pending_payload()
        p["premises"] = [{}]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1
        assert result.premises[0]["claim"] == _PREMISE_GLITCH_PLACEHOLDER_CLAIM

    def test_exact_regression_payload_strict_rejects(self) -> None:
        """Strict model_validate rejects the same raw empty-item shape."""
        p = _premises_pending_payload()
        p["premises"] = [{}]
        with pytest.raises(ValidationError, match="premises"):
            AutoDevResult.model_validate(p)

    def test_mixed_valid_and_empty_filters_to_valid_only(self) -> None:
        """A mix of valid + empty items filters down to the valid ones."""
        p = _premises_pending_payload()
        p["premises"] = [
            {"claim": "real one", "how_to_verify": "read the doc"},
            {},
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert len(result.premises) == 1
        assert result.premises[0]["claim"] == "real one"

    def test_whitespace_only_claim_strict_rejects(self) -> None:
        """A whitespace-only claim is rejected by strict model_validate."""
        p = _premises_pending_payload()
        p["premises"] = [{"claim": "   "}]
        with pytest.raises(ValidationError, match="premises"):
            AutoDevResult.model_validate(p)

    def test_whitespace_only_claim_filtered_at_parse_boundary(self) -> None:
        """A whitespace-only claim is filtered → labeled placeholder park."""
        p = _premises_pending_payload()
        p["premises"] = [{"claim": "   "}]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1
        assert result.premises[0]["claim"] == _PREMISE_GLITCH_PLACEHOLDER_CLAIM

    def test_whitespace_only_premise_strict_rejects(self) -> None:
        """Alternate-key coverage: a whitespace-only `premise` is rejected too."""
        p = _premises_pending_payload()
        p["premises"] = [{"premise": "   "}]
        with pytest.raises(ValidationError, match="premises"):
            AutoDevResult.model_validate(p)

    def test_only_unrelated_keys_rejected(self) -> None:
        """An item with neither `claim` nor `premise` at all is rejected."""
        p = _premises_pending_payload()
        p["premises"] = [{"verify_by": "read the doc"}]
        with pytest.raises(ValidationError, match="premises"):
            AutoDevResult.model_validate(p)

    def test_placeholder_passes_strict_validation(self) -> None:
        """The injected placeholder claim passes strict model_validate."""
        p = _premises_pending_payload()
        p["premises"] = [{"claim": _PREMISE_GLITCH_PLACEHOLDER_CLAIM}]
        result = AutoDevResult.model_validate(p)
        assert len(result.premises) == 1

    def test_non_dict_item_survives_filter_and_fails_loudly(self) -> None:
        """A non-dict item is left in place and fails strict validation."""
        p = _premises_pending_payload()
        p["premises"] = ["not-a-dict", {"claim": "real?"}]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == BLOCKER_REASON_VALIDATION_FAILED

    def test_all_valid_list_untouched(self) -> None:
        """No-op branch: an all-valid premises list is left unchanged."""
        result = parse_stdout(_wrap_sentinel(_premises_pending_payload()))
        assert isinstance(result, AutoDevResult)
        assert len(result.premises) == 1

    def test_validator_message_names_offending_index(self) -> None:
        """Field validator names the offending index in its error message."""
        p = _premises_pending_payload()
        p["premises"] = [{}]
        with pytest.raises(ValidationError, match=r"premises\[0\]"):
            AutoDevResult.model_validate(p)

    def test_claim_populated_accepted(self) -> None:
        """Positive coverage: a populated `claim` key is accepted."""
        p = _premises_pending_payload()
        p["premises"] = [{"claim": "the claim text"}]
        result = AutoDevResult.model_validate(p)
        assert len(result.premises) == 1

    def test_premise_populated_accepted(self) -> None:
        """Positive coverage: a populated `premise` key is accepted."""
        p = _premises_pending_payload()
        p["premises"] = [{"premise": "the premise text"}]
        result = AutoDevResult.model_validate(p)
        assert len(result.premises) == 1


# ---------------------------------------------------------------------------
# Issue #1325 — a premises_pending_verification sentinel whose every item is
# fully resolved (verified: true + a non-empty `resolution` string) is
# downgraded to stage_complete at the parse boundary instead of parking.
# Partially-resolved arrays keep only the still-open items and stay pending.
# Strict model_validate (bypassing parse_stdout) is untouched by this
# coercion — it remains parse-boundary-only, mirroring the #953/#962
# negative-test pattern above.
# ---------------------------------------------------------------------------


class TestCase1325ResolvedPremisesDowngrade:
    """Fully-resolved premises downgrade status to stage_complete (#1325)."""

    def test_all_resolved_premises_downgrade_to_stage_complete(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [
            _premise_item(claim="claim one", verified=True, resolution="Resolution 11"),
            _premise_item(claim="claim two", verified=True, resolution="Resolution 12"),
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "stage_complete"
        assert result.premises == []
        assert len(result.friction_highlights) == 2

    def test_mixed_resolved_and_unresolved_keeps_pending_with_only_unresolved(
        self,
    ) -> None:
        p = _premises_pending_payload()
        p["premises"] = [
            _premise_item(claim="resolved one", verified=True, resolution="Res 1"),
            _premise_item(claim="still open"),
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1
        assert result.premises[0]["claim"] == "still open"
        assert len(result.friction_highlights) == 1

    def test_verified_string_true_not_treated_as_resolved(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [_premise_item(verified="true", resolution="x")]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1

    def test_verified_integer_one_not_treated_as_resolved(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [_premise_item(verified=1, resolution="x")]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1

    def test_resolves_key_alias_not_honored(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [
            _premise_item(verified=True, resolves="comment 1 Resolution 11")
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1

    def test_verified_true_without_resolution_stays_pending(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [_premise_item(verified=True)]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1

    def test_resolution_without_verified_stays_pending(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [_premise_item(resolution="x")]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1

    def test_resolution_false_verified_stays_pending(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [_premise_item(verified=False, resolution="x")]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1

    def test_non_string_resolution_value_not_treated_as_resolved(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [_premise_item(verified=True, resolution={"nested": "dict"})]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1

    def test_blank_resolution_string_not_treated_as_resolved(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [_premise_item(verified=True, resolution="   ")]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1

    def test_empty_premises_array_producer_glitch_still_placeholder(self) -> None:
        """Regression guard: the #962/#430 glitch-placeholder park is untouched."""
        p = _premises_pending_payload()
        p["premises"] = [{}]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert result.premises[0]["claim"] == _PREMISE_GLITCH_PLACEHOLDER_CLAIM

    def test_next_actions_user_verify_premises_dropped_other_actions_preserved(
        self,
    ) -> None:
        p = _premises_pending_payload()
        p["premises"] = [
            _premise_item(verified=True, resolution="Resolution 11"),
        ]
        p["next_actions"] = ["user_verify_premises", "some_other_action"]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "stage_complete"
        assert result.next_actions == ["some_other_action"]

    def test_friction_highlights_cite_claim_and_resolution(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [
            _premise_item(claim="the claim text", verified=True, resolution="Res 11")
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.friction_highlights == [
            "premise resolved (issue #1325): the claim text — resolution: Res 11"
        ]

    def test_model_validate_direct_leaves_status_and_premises_unchanged(self) -> None:
        """The coercion is parse-boundary-only (mirrors the strict-rejects test)."""
        p = _premises_pending_payload()
        p["premises"] = [
            _premise_item(verified=True, resolution="Resolution 11"),
        ]
        result = AutoDevResult.model_validate(p)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1

    def test_warning_logged_once_via_warned_blocks_dedup(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        p = _premises_pending_payload()
        p["premises"] = [
            _premise_item(verified=True, resolution="Resolution 11"),
        ]
        text = _wrap_sentinel(p)
        warned_blocks: set[str] = set()
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            result1 = parse_stdout(text, warned_blocks=warned_blocks)
            result2 = parse_stdout(text, warned_blocks=warned_blocks)
        assert isinstance(result1, AutoDevResult)
        assert isinstance(result2, AutoDevResult)
        matching = [
            rec for rec in caplog.records if "resolved (see #1325)" in rec.message
        ]
        assert len(matching) == 1

    def test_new_submodules_import_without_cycle(self) -> None:
        from cw.auto_dev_result import _premises_resolution, _warn

        assert _warn is not None
        assert _premises_resolution is not None


# ---------------------------------------------------------------------------
# Issue #2432 — impact-exempt premise items (`impact: "none"` paired with a
# non-empty `impact_reason`) are dropped at the parse boundary by the same
# three-outcome coercion as #1325's resolved items, independent of `verified`.
# ---------------------------------------------------------------------------


_IMPACT_REASON_ABSENT = object()


class TestCase2432NoImpactPremisesDowngrade:
    """Impact-exempt premises downgrade status to stage_complete (#2432)."""

    def test_all_no_impact_premises_downgrade_to_stage_complete(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [
            _premise_item(claim="one", impact="none", impact_reason="orthogonal"),
            _premise_item(claim="two", impact="none", impact_reason="unrelated"),
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "stage_complete"
        assert result.premises == []
        assert len(result.friction_highlights) == 2

    def test_mixed_no_impact_and_open_keeps_pending_with_only_open(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [
            _premise_item(claim="exempt", impact="none", impact_reason="orthogonal"),
            _premise_item(claim="still open", impact="code-affecting"),
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1
        assert result.premises[0]["claim"] == "still open"
        assert len(result.friction_highlights) == 1

    def test_no_impact_case_insensitive_and_whitespace_tolerant(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [_premise_item(impact="  NoNe \n", impact_reason="orthogonal")]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "stage_complete"
        assert result.premises == []

    def test_code_affecting_value_not_treated_as_no_impact(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [
            _premise_item(impact="CODE-AFFECTING", impact_reason="orthogonal")
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1

    def test_non_string_impact_value_not_treated_as_no_impact(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [_premise_item(impact=False, impact_reason="orthogonal")]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1

    def test_blank_impact_string_not_treated_as_no_impact(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [_premise_item(impact="   ", impact_reason="orthogonal")]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1

    @pytest.mark.parametrize("reason", [_IMPACT_REASON_ABSENT, None, "", "   \t"])
    def test_impact_none_without_impact_reason_not_treated_as_no_impact(
        self, reason: object
    ) -> None:
        item = _premise_item(claim="bare none", impact="none")
        if reason is not _IMPACT_REASON_ABSENT:
            item["impact_reason"] = reason
        p = _premises_pending_payload()
        p["premises"] = [item]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1
        assert result.premises[0]["claim"] == "bare none"
        assert result.friction_highlights == []

    def test_verified_no_with_impact_none_still_downgrades(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [
            _premise_item(verified=False, impact="none", impact_reason="orthogonal")
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "stage_complete"
        assert result.premises == []

    def test_verified_no_with_impact_none_but_no_reason_stays_pending(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [_premise_item(verified=False, impact="none")]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1

    def test_no_impact_and_resolved_mixed_in_same_batch_both_downgrade(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [
            _premise_item(claim="resolved", verified=True, resolution="Res 1"),
            _premise_item(claim="exempt", impact="none", impact_reason="orthogonal"),
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "stage_complete"
        assert result.premises == []
        assert result.friction_highlights == [
            "premise resolved (issue #1325): resolved — resolution: Res 1",
            "premise no-impact (issue #2432): exempt — impact_reason: orthogonal",
        ]

    def test_friction_highlights_cite_claim_for_no_impact_reason(self) -> None:
        p = _premises_pending_payload()
        p["premises"] = [
            _premise_item(
                claim="the claim text",
                impact="none",
                impact_reason="another ticket's status; no code path reads it",
            )
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.friction_highlights == [
            "premise no-impact (issue #2432): the claim text — impact_reason: "
            "another ticket's status; no code path reads it"
        ]
        assert "impact: none" not in result.friction_highlights[0]

    def test_next_actions_user_verify_premises_dropped_for_no_impact_too(
        self,
    ) -> None:
        p = _premises_pending_payload()
        p["premises"] = [_premise_item(impact="none", impact_reason="orthogonal")]
        p["next_actions"] = ["user_verify_premises", "some_other_action"]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "stage_complete"
        assert result.next_actions == ["some_other_action"]

    def test_model_validate_direct_leaves_status_and_premises_unchanged_for_impact(
        self,
    ) -> None:
        """The coercion is parse-boundary-only (mirrors the #1325 test)."""
        p = _premises_pending_payload()
        p["premises"] = [_premise_item(impact="none", impact_reason="orthogonal")]
        result = AutoDevResult.model_validate(p)
        assert result.status == "premises_pending_verification"
        assert len(result.premises) == 1

    def test_empty_premises_array_producer_glitch_still_placeholder(self) -> None:
        """Regression guard: the #962/#430 glitch-placeholder park is untouched."""
        p = _premises_pending_payload()
        p["premises"] = [{}]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "premises_pending_verification"
        assert result.premises[0]["claim"] == _PREMISE_GLITCH_PLACEHOLDER_CLAIM

    def test_warning_logged_once_via_warned_blocks_dedup_for_impact(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        p = _premises_pending_payload()
        p["premises"] = [_premise_item(impact="none", impact_reason="orthogonal")]
        text = _wrap_sentinel(p)
        warned_blocks: set[str] = set()
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            result1 = parse_stdout(text, warned_blocks=warned_blocks)
            result2 = parse_stdout(text, warned_blocks=warned_blocks)
        assert isinstance(result1, AutoDevResult)
        assert isinstance(result2, AutoDevResult)
        expected = (
            "premises: dropped 1 item(s) — 0 resolved (see #1325), "
            "1 impact-exempt (see #2432)"
        )
        matching = [rec for rec in caplog.records if rec.getMessage() == expected]
        assert len(matching) == 1


# ---------------------------------------------------------------------------
# Issue #1130 — extend #953/#962 empty-item guards to the remaining list
# fields: commits, friction_highlights, next_actions (AutoDevResult);
# Health.shortcuts; and AgentHealthEntry.agent_id (health.agent_health_summary
# entries). Unlike #953/#962, none of these five fields backs a status-gated
# non-empty invariant, so filtering an all-blank array/list yields an empty
# result — no placeholder is injected.
# ---------------------------------------------------------------------------


class TestCase1130EmptyStringListItemsRejected:
    """Blank/whitespace-only items in commits/friction_highlights/next_actions
    are rejected by strict model_validate and filtered at the parse boundary
    (issue #1130, sibling of #953/#962).
    """

    def test_empty_string_commit_strict_rejects(self) -> None:
        p = _shipped_payload()
        p["commits"] = ["sha1", ""]
        with pytest.raises(ValidationError, match="commits"):
            AutoDevResult.model_validate(p)

    def test_whitespace_only_commit_strict_rejects(self) -> None:
        p = _shipped_payload()
        p["commits"] = ["   "]
        with pytest.raises(ValidationError, match="commits"):
            AutoDevResult.model_validate(p)

    def test_empty_string_friction_highlight_strict_rejects(self) -> None:
        p = _shipped_payload()
        p["friction_highlights"] = ["worked fine", ""]
        with pytest.raises(ValidationError, match="friction_highlights"):
            AutoDevResult.model_validate(p)

    def test_empty_string_next_action_strict_rejects(self) -> None:
        p = _shipped_payload()
        p["next_actions"] = ["wait_for_ci", ""]
        with pytest.raises(ValidationError, match="next_actions"):
            AutoDevResult.model_validate(p)

    def test_valid_list_items_untouched(self) -> None:
        p = _shipped_payload()
        p["commits"] = ["sha1", "sha2"]
        p["friction_highlights"] = ["a friction note"]
        p["next_actions"] = ["wait_for_ci"]
        result = AutoDevResult.model_validate(p)
        assert result.commits == ["sha1", "sha2"]
        assert result.friction_highlights == ["a friction note"]
        assert result.next_actions == ["wait_for_ci"]

    def test_validator_message_names_field(self) -> None:
        p1 = _shipped_payload()
        p1["commits"] = [""]
        with pytest.raises(ValidationError, match=r"commits\[0\]"):
            AutoDevResult.model_validate(p1)

        p2 = _shipped_payload()
        p2["friction_highlights"] = [""]
        with pytest.raises(ValidationError, match=r"friction_highlights\[0\]"):
            AutoDevResult.model_validate(p2)

    def test_parse_stdout_filters_empty_commit_with_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        p = _shipped_payload()
        p["commits"] = ["sha1", "", "sha2"]
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.commits == ["sha1", "sha2"]
        assert any("#1130" in rec.message for rec in caplog.records)

    def test_parse_stdout_filters_empty_friction_highlight(self) -> None:
        p = _shipped_payload()
        p["friction_highlights"] = ["", "real note"]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.friction_highlights == ["real note"]

    def test_parse_stdout_filters_empty_next_action(self) -> None:
        p = _shipped_payload()
        p["next_actions"] = ["wait_for_ci", ""]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.next_actions == ["wait_for_ci"]

    def test_parse_stdout_filters_next_action_before_blocked_coerce(self) -> None:
        """The blank-item filter runs before ``_coerce_blocked_next_actions``
        reads next_actions, so a blank item cannot cause a wrong coercion
        decision: a user-directed blocked payload with one real action and one
        blank action must keep the real action, not be wiped to [].
        """
        p = _blocked_payload()
        p["next_actions"] = ["user_resolve_x", ""]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "blocked"
        assert result.next_actions == ["user_resolve_x"]

    def test_parse_stdout_all_blank_list_filters_to_empty(self) -> None:
        """No placeholder is injected (unlike #953/#962) — an all-blank array
        simply filters down to an empty list.
        """
        p = _shipped_payload()
        p["friction_highlights"] = ["", "   "]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.friction_highlights == []

    def test_non_string_item_survives_filter_and_fails_loudly(self) -> None:
        p = _shipped_payload()
        p["commits"] = ["sha1", 123]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == BLOCKER_REASON_VALIDATION_FAILED


class TestCase1130EmptyHealthShortcutRejected:
    """Blank/whitespace-only ``Health.shortcuts`` items are rejected and
    filtered the same way (issue #1130).
    """

    def test_empty_string_shortcut_strict_rejects(self) -> None:
        with pytest.raises(ValidationError, match="shortcuts"):
            Health(
                shortcuts=["ok", ""],
                any_incomplete_risk=False,
                recommendation="PROCEED",
            )

    def test_whitespace_only_shortcut_strict_rejects(self) -> None:
        with pytest.raises(ValidationError, match="shortcuts"):
            Health(
                shortcuts=["   "],
                any_incomplete_risk=False,
                recommendation="PROCEED",
            )

    def test_valid_shortcuts_untouched(self) -> None:
        health = Health(
            shortcuts=["skipped lint", "used TODO"],
            any_incomplete_risk=False,
            recommendation="PROCEED",
        )
        assert health.shortcuts == ["skipped lint", "used TODO"]

    def test_parse_stdout_filters_empty_shortcut_with_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        p = _shipped_payload()
        p["ticket_id"] = "GEN-shortcut-1130"
        p["health"]["shortcuts"] = ["ok", ""]
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.health.shortcuts == ["ok"]
        assert any(
            "GEN-shortcut-1130" in rec.message and "#1130" in rec.message
            for rec in caplog.records
        )


class TestCase1130EmptyAgentIdRejected:
    """Blank/whitespace-only ``AgentHealthEntry.agent_id`` values are rejected
    and filtered at the parse boundary (issue #1130).
    """

    def test_empty_agent_id_strict_rejects(self) -> None:
        with pytest.raises(ValidationError, match="agent_id"):
            AgentHealthEntry(agent_id="", confidence="HIGH")

    def test_whitespace_only_agent_id_strict_rejects(self) -> None:
        with pytest.raises(ValidationError, match="agent_id"):
            AgentHealthEntry(agent_id="   ", confidence="HIGH")

    def test_valid_agent_id_untouched(self) -> None:
        entry = AgentHealthEntry(agent_id="impl-agent-abc", confidence="HIGH")
        assert entry.agent_id == "impl-agent-abc"

    def test_parse_stdout_filters_empty_agent_id_entry_with_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        p = _shipped_payload()
        p["ticket_id"] = "GEN-agentid-1130"
        p["health"]["agent_health_summary"] = [
            {"agent_id": "", "confidence": "LOW"},
            {"agent_id": "impl-agent-abc", "confidence": "HIGH"},
        ]
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert len(result.health.agent_health_summary) == 1
        assert result.health.agent_health_summary[0].agent_id == "impl-agent-abc"
        assert any(
            "GEN-agentid-1130" in rec.message and "#1130" in rec.message
            for rec in caplog.records
        )

    def test_mixed_valid_and_blank_agent_id_filters_to_valid_only(self) -> None:
        p = _shipped_payload()
        p["health"]["agent_health_summary"] = [
            {"agent_id": "   ", "confidence": "MEDIUM"},
            {"agent_id": "plan-reviewer-xyz", "confidence": "HIGH"},
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert len(result.health.agent_health_summary) == 1
        assert result.health.agent_health_summary[0].agent_id == "plan-reviewer-xyz"

    def test_all_blank_agent_health_summary_filters_to_empty_list(self) -> None:
        """No placeholder is injected (unlike #953/#962) — an all-blank array
        simply filters down to an empty list.
        """
        p = _shipped_payload()
        p["health"]["agent_health_summary"] = [
            {"agent_id": "", "confidence": "LOW"},
            {"agent_id": "   ", "confidence": "MEDIUM"},
        ]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.health.agent_health_summary == []


# ---------------------------------------------------------------------------
# Issue #430 — Case 2: downgrade_applied=True requires scope.tier='small' —
# relax to require only the status, not tier (a producer reporting original
# tier='large' is now accepted).
# ---------------------------------------------------------------------------


class TestCase2DowngradeAppliedLargeTierCoerce:
    """downgrade_applied=True with scope.tier='large' now parses.

    The original invariant rejected any downgrade=True + tier!='small'
    combination. A producer that reports the original tier='large' would
    fail as validation_failed. Relax the invariant: require only
    status='review_pending_approval'; accept any tier value.

    The genuinely-malformed case (downgrade=True on a non-review_pending
    status) must still fail.
    """

    def _downgrade_large_payload(self) -> dict[str, Any]:
        p = _review_pending_payload()
        p["health"]["downgrade_applied"] = True
        # tier remains 'large' — the producer reported the original tier
        assert p["scope"]["tier"] == "large"
        return p

    @pytest.mark.parametrize(
        "tier",
        ["large", "small"],
    )
    def test_downgrade_applied_accepted_with_any_tier(self, tier: str) -> None:
        """downgrade_applied=True parses regardless of scope.tier."""
        p = _review_pending_payload()
        p["scope"]["tier"] = tier
        if tier == "large":
            # large post-impl stage requires lines_actual set
            p["scope"]["lines_actual"] = 580
        p["health"]["downgrade_applied"] = True
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "review_pending_approval"
        assert result.health.downgrade_applied is True

    def test_downgrade_applied_wrong_status_still_rejects(self) -> None:
        """downgrade=True on shipped still fails (genuinely malformed)."""
        p = _shipped_payload()
        p["health"]["downgrade_applied"] = True
        with pytest.raises(ValidationError, match="downgrade_applied"):
            AutoDevResult.model_validate(p)

    def test_downgrade_applied_blocked_still_rejects(self) -> None:
        """downgrade=True on blocked still fails (genuinely malformed)."""
        p = _blocked_payload()
        p["health"]["downgrade_applied"] = True
        with pytest.raises(ValidationError, match="downgrade_applied"):
            AutoDevResult.model_validate(p)


# ---------------------------------------------------------------------------
# Issue #430 — Case 3: merge_gate_blocked requires scope.tier='small' —
# relax so a large ticket that hit a merge gate is accepted.
# ---------------------------------------------------------------------------


class TestCase3MergeGateBlockedLargeTierCoerce:
    """merge_gate_blocked now parses regardless of scope.tier.

    The original §4.1 invariant rejected merge_gate_blocked + tier!='small'.
    A large ticket hitting a merge gate was rejected as validation_failed.
    Relax: accept any tier value for merge_gate_blocked status.

    A genuinely-malformed sentinel (wrong status) still fails.
    """

    @pytest.mark.parametrize(
        "tier",
        ["large", "small"],
    )
    def test_merge_gate_blocked_accepted_with_any_tier(self, tier: str) -> None:
        """merge_gate_blocked parses regardless of scope.tier."""
        p = _merge_gate_payload()
        p["scope"]["tier"] = tier
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "merge_gate_blocked"

    def test_merge_gate_blocked_large_tier_strict_also_parses(self) -> None:
        """model_validate also accepts merge_gate_blocked + tier='large'."""
        p = _merge_gate_payload()
        p["scope"]["tier"] = "large"
        result = AutoDevResult.model_validate(p)
        assert result.status == "merge_gate_blocked"
        assert result.scope.tier == "large"

    def test_shipped_with_large_tier_still_valid(self) -> None:
        """Relaxing merge_gate_blocked tier check must not affect other statuses."""
        p = _shipped_payload()
        p["scope"]["tier"] = "large"
        # shipped+large is valid (no tier constraint on shipped)
        result = AutoDevResult.model_validate(p)
        assert result.status == "shipped"


# ---------------------------------------------------------------------------
# Issue #777 — merge_gate_blocked may carry a non-null blocker to surface the
# reason (prior_pipeline_pr_open) for file-overlap detection.
# ---------------------------------------------------------------------------


class TestMergeGateBlockedWithBlocker:
    """merge_gate_blocked may carry a non-null blocker (issue #777)."""

    def test_merge_gate_blocked_with_blocker_parses(self) -> None:
        p = _merge_gate_payload()
        p["blocker"] = {
            "stage": "stage4a_merge_gate",
            "reason": BLOCKER_REASON_PRIOR_PIPELINE_PR_OPEN,
            "details": "PR #776 (dev/315) shares files: src/cw/finalize.py",
        }
        result = AutoDevResult.model_validate(p)
        assert result.status == "merge_gate_blocked"
        assert result.blocker is not None
        assert result.blocker.reason == BLOCKER_REASON_PRIOR_PIPELINE_PR_OPEN

    def test_merge_gate_blocked_null_blocker_still_parses(self) -> None:
        p = _merge_gate_payload()
        assert p["blocker"] is None
        result = AutoDevResult.model_validate(p)
        assert result.status == "merge_gate_blocked"
        assert result.blocker is None

    def test_scope_exceeded_non_null_blocker_still_rejected(self) -> None:
        p = _scope_exceeded_payload()
        p["blocker"] = {
            "stage": "stage1_plan",
            "reason": "scope_too_large",
            "details": "",
        }
        with pytest.raises(ValidationError, match="blocker must be null"):
            AutoDevResult.model_validate(p)

    def test_merge_gate_blocked_with_blocker_via_parse_stdout(self) -> None:
        p = _merge_gate_payload()
        p["blocker"] = {
            "stage": "stage4a_merge_gate",
            "reason": BLOCKER_REASON_PRIOR_PIPELINE_PR_OPEN,
            "details": "PR #776 open; file overlap detected: src/cw/finalize.py",
        }
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "merge_gate_blocked"
        assert result.blocker is not None
        assert result.blocker.reason == BLOCKER_REASON_PRIOR_PIPELINE_PR_OPEN

    def test_blocker_reason_constant_value(self) -> None:
        assert BLOCKER_REASON_PRIOR_PIPELINE_PR_OPEN == "prior_pipeline_pr_open"


# ---------------------------------------------------------------------------
# Issue #1870 — empty_diff_blocked: the branch exists but measures zero commits
# ahead of origin/<default_branch>, so there is nothing to review or ship.
# Post-branch (unlike scope_exceeded/forbidden_area), so it may carry a
# blocker and a non-null branch.
# ---------------------------------------------------------------------------


def _empty_diff_payload() -> dict[str, Any]:
    """Minimal valid empty_diff_blocked payload (#1870)."""
    return {
        "schema_version": 5,
        "ticket_id": "GEN-1870",
        "status": "empty_diff_blocked",
        "stage_reached": "stage3_review",
        "scope": {
            "tier": "small",
            "files": 0,
            "lines_estimate": 0,
            "lines_actual": 0,
            "forbidden_touched": False,
        },
        "plan_source": "none",
        "branch": "dev/1870",
        "worktree_path": "/tmp/wt/gen-1870",
        "fork_point_sha": None,
        "commits": [],
        "pr": None,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "MEDIUM",
            "any_incomplete_risk": True,
            "shortcuts": [],
            "recommendation": "EXIT_FOR_HUMAN_REVIEW",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": None,
        "next_actions": [],
    }


class TestEmptyDiffBlockedStatus:
    """#1870: the new closed-enum Status value and its invariants."""

    def test_null_blocker_parses(self) -> None:
        p = _empty_diff_payload()
        result = AutoDevResult.model_validate(p)
        assert result.status == "empty_diff_blocked"
        assert result.blocker is None

    def test_populated_blocker_parses(self) -> None:
        p = _empty_diff_payload()
        p["blocker"] = {
            "stage": "stage3_review",
            "reason": EMPTY_DIFF_BLOCKER_REASON,
            "details": "Branch dev/1870 measures an empty diff against origin/main.",
        }
        result = AutoDevResult.model_validate(p)
        assert result.blocker is not None
        assert result.blocker.reason == EMPTY_DIFF_BLOCKER_REASON

    def test_unrelated_blocker_reason_still_parses(self) -> None:
        """blocker.reason stays an open enum for this status (§4.2)."""
        p = _empty_diff_payload()
        p["blocker"] = {
            "stage": "stage2_impl",
            "reason": "some_future_reason",
            "details": "",
        }
        result = AutoDevResult.model_validate(p)
        assert result.blocker is not None
        assert result.blocker.reason == "some_future_reason"

    def test_non_empty_next_actions_rejected(self) -> None:
        """Terminal-reject membership: nothing for a consumer to act on."""
        p = _empty_diff_payload()
        p["next_actions"] = ["user_approve_review"]
        with pytest.raises(ValidationError, match="terminal-reject"):
            AutoDevResult.model_validate(p)

    def test_non_null_branch_accepted(self) -> None:
        """Inverse of test_pre_branch_status_rejects_branch: NOT a pre-branch
        status. The branch was pushed; it is its *content* that is empty, so the
        operator needs the branch name to triage (#1870)."""
        from cw.auto_dev_result import _PRE_BRANCH_STATUSES

        assert "empty_diff_blocked" not in _PRE_BRANCH_STATUSES
        result = AutoDevResult.model_validate(_empty_diff_payload())
        assert result.branch == "dev/1870"

    def test_post_impl_requires_scope_tier(self) -> None:
        p = _empty_diff_payload()
        p["scope"]["tier"] = None
        with pytest.raises(ValidationError, match=r"scope\.tier must be non-null"):
            AutoDevResult.model_validate(p)

    def test_post_impl_requires_lowest_agent_confidence(self) -> None:
        p = _empty_diff_payload()
        p["health"]["lowest_agent_confidence"] = None
        with pytest.raises(
            ValidationError, match="lowest_agent_confidence must be non-null"
        ):
            AutoDevResult.model_validate(p)

    def test_stage2_impl_is_also_legal(self) -> None:
        """Both IMPL and REVIEW may detect an empty diff (adopted assumption 2)."""
        p = _empty_diff_payload()
        p["stage_reached"] = "stage2_impl"
        result = AutoDevResult.model_validate(p)
        assert result.stage_reached == "stage2_impl"

    def test_parses_through_parse_stdout(self) -> None:
        result = parse_stdout(_wrap_sentinel(_empty_diff_payload()))
        assert isinstance(result, AutoDevResult)
        assert result.status == "empty_diff_blocked"

    def test_is_a_salvage_terminal_status(self) -> None:
        """SALVAGE_TERMINAL_STATUSES is hand-maintained, NOT derived from
        STAGE_FAILURE_STATUSES — membership has to be asserted explicitly or a
        crashed worker's empty-diff sentinel gets re-dispatched (#1870)."""
        assert "empty_diff_blocked" in SALVAGE_TERMINAL_STATUSES

    def test_blocker_reason_constant_value(self) -> None:
        assert EMPTY_DIFF_BLOCKER_REASON == "empty_diff_no_commits"

    def test_status_constant_value(self) -> None:
        """#3537: one public constant behind the codex empty-diff producers."""
        from cw.auto_dev_result.schema._vocab import EMPTY_DIFF_STATUS

        assert EMPTY_DIFF_STATUS == "empty_diff_blocked"
        assert EMPTY_DIFF_STATUS in STAGE_FAILURE_STATUSES
        assert EMPTY_DIFF_STATUS in SALVAGE_TERMINAL_STATUSES


# ---------------------------------------------------------------------------
# Issue #1862 — stale_dispatch: this ticket already has an open, unmerged PR
# from an earlier dispatch, so the run refuses rather than re-implementing on
# top of work already in review.
# ---------------------------------------------------------------------------


def _stale_dispatch_payload() -> dict[str, Any]:
    """Minimal valid stale_dispatch payload (#1862).

    Shaped as the Stage 0 intake self-check emits it: a pre-impl exit
    (``stage1_pre_flight``), so ``scope.tier`` / ``scope.lines_actual`` /
    ``health.lowest_agent_confidence`` are null and ``branch`` is null.
    """
    return {
        "schema_version": 6,
        "ticket_id": "GEN-1862",
        "status": "stale_dispatch",
        "stage_reached": "stage1_pre_flight",
        "scope": {
            "tier": None,
            "files": 0,
            "lines_estimate": 0,
            "lines_actual": None,
            "forbidden_touched": False,
        },
        "plan_source": "none",
        "branch": None,
        "worktree_path": "/tmp/wt/gen-1862",
        "fork_point_sha": None,
        "commits": [],
        "pr": None,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": None,
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "EXIT_FOR_HUMAN_REVIEW",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": None,
        "next_actions": [],
    }


class TestStaleDispatchStatus:
    """#1862: the new closed-enum Status value and its invariants."""

    def test_null_blocker_parses(self) -> None:
        result = AutoDevResult.model_validate(_stale_dispatch_payload())
        assert result.status == "stale_dispatch"
        assert result.blocker is None

    def test_populated_blocker_parses(self) -> None:
        p = _stale_dispatch_payload()
        p["blocker"] = {
            "stage": "stage1_pre_flight",
            "reason": STALE_DISPATCH_BLOCKER_REASON,
            "details": "PR #1899 (dev/1862) is open and awaiting review.",
        }
        result = AutoDevResult.model_validate(p)
        assert result.blocker is not None
        assert result.blocker.reason == STALE_DISPATCH_BLOCKER_REASON

    def test_blocker_reason_constant_value(self) -> None:
        assert STALE_DISPATCH_BLOCKER_REASON == "pr_already_open"

    def test_non_empty_next_actions_rejected(self) -> None:
        """Terminal-reject membership: nothing for a consumer to act on."""
        p = _stale_dispatch_payload()
        p["next_actions"] = ["user_approve_review"]
        with pytest.raises(ValidationError, match="terminal-reject"):
            AutoDevResult.model_validate(p)

    def test_non_null_pr_rejected(self) -> None:
        """`pr` stays required-null: the discovered PR travels in blocker.details.

        A non-null `pr` would claim *this* run created it (#1862).
        """
        p = _stale_dispatch_payload()
        p["pr"] = {
            "number": 1899,
            "url": "https://github.com/foo/bar/pull/1899",
            "auto_merge": True,
            "base": "main",
        }
        with pytest.raises(ValidationError, match="pr must be null"):
            AutoDevResult.model_validate(p)

    def test_not_a_pre_branch_status(self) -> None:
        """Adopted assumption 2: legal at both PLAN (pre-branch) and mid-IMPL
        (post-branch), so a branch payload must not be forbidden (#1862)."""
        from cw.auto_dev_result import _PRE_BRANCH_STATUSES

        assert "stale_dispatch" not in _PRE_BRANCH_STATUSES

    def test_mid_impl_report_with_branch_parses(self) -> None:
        """The post-branch variant: discovered at Stage 1/2 after a resume."""
        p = _stale_dispatch_payload()
        p["stage_reached"] = "stage2_impl"
        p["branch"] = "dev/1862"
        p["scope"]["tier"] = "small"
        p["scope"]["lines_actual"] = 0
        p["health"]["lowest_agent_confidence"] = "HIGH"
        result = AutoDevResult.model_validate(p)
        assert result.status == "stale_dispatch"
        assert result.branch == "dev/1862"

    def test_parses_through_parse_stdout(self) -> None:
        result = parse_stdout(_wrap_sentinel(_stale_dispatch_payload()))
        assert isinstance(result, AutoDevResult)
        assert result.status == "stale_dispatch"

    def test_is_a_stage_failure_status(self) -> None:
        assert "stale_dispatch" in STAGE_FAILURE_STATUSES

    def test_is_a_salvage_terminal_status(self) -> None:
        """SALVAGE_TERMINAL_STATUSES is hand-maintained, NOT derived from
        STAGE_FAILURE_STATUSES — membership has to be asserted explicitly or a
        crashed worker's stale-dispatch sentinel gets re-dispatched (#1862)."""
        assert "stale_dispatch" in SALVAGE_TERMINAL_STATUSES

    def test_routes_to_blocked_on_user(self) -> None:
        assert (
            queue_status_for_terminal_sentinel("stale_dispatch")
            == QueueItemStatus.BLOCKED_ON_USER
        )

    @pytest.mark.parametrize("version", sorted(SUPPORTED_SCHEMA_VERSIONS - {1}))
    def test_accepted_under_every_supported_schema_version(self, version: int) -> None:
        """Rollout exception (#1862), same terms as empty_diff_blocked's.

        v1 is excluded: it predates every post-v1 status and no producer emits
        it (the `no_op` v2 gate is the only version-gated status check).
        """
        p = _stale_dispatch_payload()
        p["schema_version"] = version
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "stale_dispatch"

    def test_v7_is_a_supported_schema_version(self) -> None:
        assert 7 in SUPPORTED_SCHEMA_VERSIONS


# ---------------------------------------------------------------------------
# Issue #2102 — plan_draft_fingerprint: the per-draft content hash that binds a
# plan approval to the draft it was actually given for (schema v8).
# ---------------------------------------------------------------------------


class TestPlanDraftFingerprintField:
    """The plan stage emits the draft's fingerprint so `cw dev-queue approve`
    can bind the approval it records to that exact draft (#2102)."""

    def test_current_schema_version_is_9(self) -> None:
        assert AUTO_DEV_RESULT_CURRENT_SCHEMA_VERSION == 9
        assert 9 in SUPPORTED_SCHEMA_VERSIONS

    def test_v8_payload_carries_plan_draft_fingerprint(self) -> None:
        payload = _plan_pending_payload()
        payload["schema_version"] = 8
        payload["plan_draft_fingerprint"] = "a" * 64
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, AutoDevResult)
        assert result.plan_draft_fingerprint == "a" * 64

    def test_payload_without_plan_draft_fingerprint_parses_as_none(self) -> None:
        """Back-compat: a pre-#2102 producer omits the key entirely."""
        payload = _plan_pending_payload()
        payload["schema_version"] = 7
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, AutoDevResult)
        assert result.plan_draft_fingerprint is None

    @pytest.mark.parametrize(
        "malformed",
        ["a" * 62, "A" * 64, "a" * 65, "", "not-a-digest"],
        ids=["truncated-62", "uppercase", "padded-65", "empty", "prose"],
    )
    def test_malformed_fingerprint_is_rejected_at_the_model(
        self, malformed: str
    ) -> None:
        """#2382: a 62-character copy of a 64-character digest reached
        `cw dev-queue approve` and re-opened the gate every round. The shape
        is a producer bug, never evidence — the model rejects it, naming the
        length so the worker sees a truncation for what it is."""
        payload = _plan_pending_payload()
        payload["schema_version"] = 8
        payload["plan_draft_fingerprint"] = malformed
        with pytest.raises(ValidationError) as excinfo:
            AutoDevResult.model_validate(payload)
        message = str(excinfo.value)
        assert "plan_draft_fingerprint" in message
        assert "64-character lowercase hex" in message
        assert f"got {len(malformed)} characters" in message

    def test_malformed_fingerprint_on_transcript_path_is_validation_failed(
        self,
    ) -> None:
        """The transcript fallback has no coercion for this field: the
        synthetic blocker surfaces the bad value instead of routing on it."""
        payload = _plan_pending_payload()
        payload["schema_version"] = 8
        payload["plan_draft_fingerprint"] = "a" * 62
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, BlockedResult)
        assert result.blocker.reason == "validation_failed"
        assert "plan_draft_fingerprint" in result.blocker.details

    def test_contract_doc_states_one_current_schema_version(self) -> None:
        """The v8 bump left §3.3's current-version statement behind at `5`,
        contradicting §8. Pin both statements to the parser so the next bump
        cannot silently strand one of them."""
        from tests._shared.workflow_text import _REPO_ROOT

        doc = (_REPO_ROOT / "docs" / "headless-contract.md").read_text(encoding="utf-8")
        current = AUTO_DEV_RESULT_CURRENT_SCHEMA_VERSION
        assert f"`schema_version: {current}` is the current contract." in doc
        field_notes = doc[doc.index("### 3.3 Field Notes") :]
        start = field_notes.index("| `schema_version` |")
        row = field_notes[start : field_notes.index("\n", start)]
        assert f"Currently `{current}`" in row

    def test_producer_doc_bump_heading_names_the_current_version(self) -> None:
        """`auto-dev.md`'s bump-history heading is the producer-side twin of the
        §3.3 row above; left at an older version it tells the producer to stamp
        a version the parser has already moved past."""
        from tests._shared.workflow_text import _cmd

        current = AUTO_DEV_RESULT_CURRENT_SCHEMA_VERSION
        assert f"**`schema_version: {current}`**" in _cmd("auto-dev.md")

    def test_headless_contract_states_one_directional_reason_conformance(
        self,
    ) -> None:
        """#2415: registering a reason in KNOWN_BLOCKER_REASONS does not require
        a matching row in auto-dev.md's table -- only the reverse direction is
        enforced by test_agent_comment_provenance.py's
        test_every_documented_reason_is_registered. The doc previously claimed
        a bidirectional lockstep that does not exist."""
        from tests._shared.workflow_text import _REPO_ROOT

        doc = (_REPO_ROOT / "docs" / "headless-contract.md").read_text(encoding="utf-8")
        assert "test_every_documented_reason_is_registered" in doc
        assert "enforces only one direction" in doc
        assert "a doc-conformance test keeps in lockstep" not in doc


# ---------------------------------------------------------------------------
# Issue #430 — Case 4: scope_exceeded / forbidden_area emitted at/after
# stage2_impl carry non-null branch and/or lines_actual. Extend the no_op
# stray-branch/lines coerce to scope_exceeded and forbidden_area.
# ---------------------------------------------------------------------------


class TestCase4ScopeExceededForbiddenAreaStrayFieldsCoerce:
    """parse_stdout coerces stray branch/lines_actual on scope_exceeded/forbidden_area.

    A producer that exits with scope_exceeded or forbidden_area at/after
    stage2_impl may emit a non-null branch or lines_actual. The §3.3 pre-branch
    and lines_actual invariants previously rejected these sentinels as
    validation_failed. Extend the no_op coerce to these statuses.

    Strict model_validate still rejects the shapes (negative tests below).
    """

    def _scope_exceeded_at_stage2_payload(self) -> dict[str, Any]:
        """scope_exceeded at stage2_impl with stray branch + lines_actual."""
        p = _scope_exceeded_payload()
        p["stage_reached"] = "stage2_impl"
        p["branch"] = "dev/gen-5-scope-exceeded"
        p["scope"]["lines_actual"] = 120
        return p

    def _forbidden_area_at_stage2_payload(self) -> dict[str, Any]:
        """forbidden_area at stage2_impl with stray branch + lines_actual."""
        p = _forbidden_area_payload()
        p["stage_reached"] = "stage2_impl"
        p["branch"] = "dev/gen-6-forbidden"
        p["scope"]["lines_actual"] = 55
        return p

    @pytest.mark.parametrize(
        ("payload_fn", "expected_status"),
        [
            (
                lambda: {
                    **_scope_exceeded_payload(),
                    "stage_reached": "stage2_impl",
                    "branch": "dev/gen-5-scope",
                    "scope": {
                        **_scope_exceeded_payload()["scope"],
                        "lines_actual": 120,
                    },
                },
                "scope_exceeded",
            ),
            (
                lambda: {
                    **_forbidden_area_payload(),
                    "stage_reached": "stage2_impl",
                    "branch": "dev/gen-6-forbidden",
                    "scope": {
                        **_forbidden_area_payload()["scope"],
                        "lines_actual": 55,
                    },
                },
                "forbidden_area",
            ),
        ],
    )
    def test_stray_branch_and_lines_actual_coerced(
        self, payload_fn: Any, expected_status: str
    ) -> None:
        """parse_stdout coerces stray branch/lines_actual on terminal statuses."""
        result = parse_stdout(_wrap_sentinel(payload_fn()))
        assert isinstance(result, AutoDevResult)
        assert result.status == expected_status
        assert result.branch is None

    def test_scope_exceeded_stray_branch_only_coerced(self) -> None:
        """Stray branch alone (lines_actual already null) is also coerced."""
        p = _scope_exceeded_payload()
        p["stage_reached"] = "stage1_plan"  # pre-impl exit — branch still stray
        p["branch"] = "dev/gen-5-stray"
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "scope_exceeded"
        assert result.branch is None

    def test_forbidden_area_post_impl_lines_actual_preserved(self) -> None:
        """At post-impl stages, lines_actual is valid and must NOT be coerced.

        A producer exiting forbidden_area at stage2_impl after doing some impl
        work emits a non-null lines_actual. This is correct per §3.3. The coerce
        must NOT null it out, and the payload must parse cleanly.
        """
        p = _forbidden_area_payload()
        p["stage_reached"] = "stage2_impl"
        p["scope"]["lines_actual"] = 88
        # branch is already None in _forbidden_area_payload
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "forbidden_area"
        # lines_actual is preserved (not coerced) at post-impl stage
        assert result.scope.lines_actual == 88

    def test_scope_exceeded_pre_impl_stray_lines_actual_coerced(self) -> None:
        """At pre-impl stage, stray lines_actual IS coerced to null."""
        p = _scope_exceeded_payload()
        # stage1_plan is pre-impl; stray lines_actual triggers coerce
        assert p["stage_reached"] == "stage1_plan"
        p["scope"]["lines_actual"] = 20
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "scope_exceeded"
        assert result.scope.lines_actual is None

    def test_scope_exceeded_strict_rejects_stray_branch(self) -> None:
        """Strict model_validate still rejects scope_exceeded + non-null branch."""
        p = _scope_exceeded_payload()
        p["branch"] = "dev/gen-5-stray"
        with pytest.raises(ValidationError):
            AutoDevResult.model_validate(p)

    def test_forbidden_area_strict_rejects_stray_lines_actual(self) -> None:
        """Strict model_validate still rejects forbidden_area + non-null lines_actual
        at a pre-impl stage."""
        p = _forbidden_area_payload()
        # stage1_plan is pre-impl — lines_actual must be null
        p["scope"]["lines_actual"] = 50
        with pytest.raises(ValidationError, match="lines_actual"):
            AutoDevResult.model_validate(p)

    def test_scope_exceeded_stray_commits_coerced(self) -> None:
        """Stray commits are also coerced to empty for scope_exceeded."""
        p = _scope_exceeded_payload()
        p["commits"] = ["sha1", "sha2"]
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "scope_exceeded"
        assert result.commits == []

    def test_clean_scope_exceeded_unchanged(self) -> None:
        """Clean scope_exceeded (already null branch + lines_actual) is untouched."""
        result = parse_stdout(_wrap_sentinel(_scope_exceeded_payload()))
        assert isinstance(result, AutoDevResult)
        assert result.status == "scope_exceeded"
        assert result.branch is None

    def test_clean_forbidden_area_unchanged(self) -> None:
        """Clean forbidden_area (already null branch + lines_actual) is untouched."""
        result = parse_stdout(_wrap_sentinel(_forbidden_area_payload()))
        assert isinstance(result, AutoDevResult)
        assert result.status == "forbidden_area"
        assert result.branch is None


# ---------------------------------------------------------------------------
# Issue #430 — Case 5: Blocker rejects retry_delay_seconds set without
# retry_eligible=True; an older producer omitting retry_eligible (→ None)
# fails the whole sentinel. Treat None as "not set" (legitimate) or coerce
# to True when retry_delay_seconds is present.
# ---------------------------------------------------------------------------


class TestCase5BlockerRetryEligibleNoneWithDelay:
    """Blocker now accepts retry_eligible=None with a non-null retry_delay_seconds.

    An older producer omitting retry_eligible (defaults to None) paired with
    a non-null retry_delay_seconds previously failed the _check_retry_invariants
    validator. Coerce: when retry_delay_seconds is set and retry_eligible is
    None, treat it as retry_eligible=True (the producer implied retryability
    by supplying a delay).

    Genuinely malformed cases (retry_eligible=False with a delay) still fail.
    """

    @pytest.mark.parametrize(
        ("retry_eligible", "retry_delay_seconds"),
        [
            (None, 60),  # older producer omits retry_eligible
            (None, 0),  # delay of 0 is also valid
            (True, 120),  # explicit True still works
        ],
    )
    def test_retry_delay_with_none_or_true_eligible_parses(
        self, retry_eligible: bool | None, retry_delay_seconds: int
    ) -> None:
        """retry_delay_seconds with retry_eligible=None or True now parses."""
        p = _blocked_payload()
        p["blocker"]["retry_eligible"] = retry_eligible
        p["blocker"]["retry_delay_seconds"] = retry_delay_seconds
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "blocked"
        assert result.blocker is not None
        assert result.blocker.retry_delay_seconds == retry_delay_seconds

    def test_retry_eligible_false_with_delay_still_rejects(self) -> None:
        """retry_eligible=False with a delay is genuinely malformed — still fails."""
        p = _blocked_payload()
        p["blocker"]["retry_eligible"] = False
        p["blocker"]["retry_delay_seconds"] = 30
        with pytest.raises(ValidationError, match="retry_delay_seconds"):
            AutoDevResult.model_validate(p)

    def test_retry_eligible_none_no_delay_still_valid(self) -> None:
        """retry_eligible=None without a delay is the legacy shape — still valid."""
        p = _blocked_payload()
        assert p["blocker"].get("retry_eligible") is None
        assert p["blocker"].get("retry_delay_seconds") is None
        result = AutoDevResult.model_validate(p)
        assert result.blocker is not None
        assert result.blocker.retry_eligible is None
        assert result.blocker.retry_delay_seconds is None

    def test_retry_eligible_none_with_delay_coerced_to_true_via_parse_stdout(
        self,
    ) -> None:
        """End-to-end: parse_stdout coerces retry_eligible=None+delay to eligible."""
        p = _blocked_payload()
        p["blocker"]["retry_eligible"] = None
        p["blocker"]["retry_delay_seconds"] = 45
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.blocker is not None
        assert result.blocker.retry_delay_seconds == 45
        # After coerce, retry_eligible is True
        assert result.blocker.retry_eligible is True

    def test_negative_delay_still_rejected_even_with_none_eligible(self) -> None:
        """Negative delay is always malformed regardless of retry_eligible."""
        p = _blocked_payload()
        p["blocker"]["retry_eligible"] = None
        p["blocker"]["retry_delay_seconds"] = -1
        with pytest.raises(ValidationError, match="retry_delay_seconds"):
            AutoDevResult.model_validate(p)


# ---------------------------------------------------------------------------
# TestB2StatusSets — RFC 0005 B2 frozensets and constants
# ---------------------------------------------------------------------------


class TestB2StatusSets:
    """RFC 0005 B2 stage-advance status sets and constants."""

    def test_stage_success_statuses(self) -> None:
        assert frozenset({"shipped", "stage_complete"}) == STAGE_SUCCESS_STATUSES

    def test_stage_complete_in_stage_success_statuses(self) -> None:
        """stage_complete (#699) in STAGE_SUCCESS_STATUSES — Rule 3 routes it."""
        assert "stage_complete" in STAGE_SUCCESS_STATUSES

    def test_stage_failure_statuses(self) -> None:
        assert (
            frozenset(
                {
                    "blocked",
                    "merge_gate_blocked",
                    "scope_exceeded",
                    "forbidden_area",
                    # #1870: a branch measured with zero commits ahead of
                    # origin/<default_branch> is a stage failure, not a pause.
                    "empty_diff_blocked",
                    # #1862: this ticket already has an open, unmerged PR from
                    # an earlier dispatch — a stage failure, not a pause.
                    "stale_dispatch",
                }
            )
            == STAGE_FAILURE_STATUSES
        )

    def test_scope_gated_approval_statuses(self) -> None:
        assert (
            frozenset({"plan_pending_approval", "review_pending_approval"})
            == SCOPE_GATED_APPROVAL_STATUSES
        )

    def test_scope_tier_small(self) -> None:
        assert SCOPE_TIER_SMALL == "small"

    def test_paused_is_superset_of_scope_gated(self) -> None:
        """DRY composition: PAUSED_FOR_USER_INPUT_STATUSES includes scope-gated."""
        assert SCOPE_GATED_APPROVAL_STATUSES.issubset(PAUSED_FOR_USER_INPUT_STATUSES)

    def test_paused_composed_from_scope_gated(self) -> None:
        """SCOPE_GATED_APPROVAL_STATUSES compose into PAUSED (no duplication)."""
        # Both plan_pending_approval and review_pending_approval must be in PAUSED
        assert "plan_pending_approval" in PAUSED_FOR_USER_INPUT_STATUSES
        assert "review_pending_approval" in PAUSED_FOR_USER_INPUT_STATUSES


class TestQueueStatusForTerminalSentinel:
    """#1566: shared dispatch/salvage classifier for terminal sentinels."""

    def test_salvage_hold_statuses_composition(self) -> None:
        assert (
            STAGE_FAILURE_STATUSES
            | PAUSED_FOR_USER_INPUT_STATUSES
            | frozenset({"merge_pending"})
        ) == SALVAGE_HOLD_STATUSES

    @pytest.mark.parametrize("status", sorted(SALVAGE_HOLD_STATUSES))
    def test_hold_statuses_route_to_blocked_on_user(self, status: str) -> None:
        assert (
            queue_status_for_terminal_sentinel(cast("Status", status))
            == QueueItemStatus.BLOCKED_ON_USER
        )

    @pytest.mark.parametrize(
        "status", sorted(set(get_args(Status)) - SALVAGE_HOLD_STATUSES)
    )
    def test_non_hold_statuses_route_to_completed(self, status: str) -> None:
        assert (
            queue_status_for_terminal_sentinel(cast("Status", status))
            == QueueItemStatus.COMPLETED
        )


# ---------------------------------------------------------------------------
# RFC 0005 B2 — stage_complete (#699)
#
# IMPL pushes a branch but does NOT create a PR (FINALIZE does). The old
# sentinel used "shipped" which requires a non-null pr and wait_for_ci —
# both absent from IMPL's output — causing validation_failed → retry cap →
# FAILED. stage_complete is the PR-less intermediate stage-success status;
# existing validators already enforce pr=null + no wait_for_ci for any
# status != "shipped" and blocker=null for any status != "blocked".
# ---------------------------------------------------------------------------


def _stage_complete_payload() -> dict[str, Any]:
    """Minimal valid stage_complete payload (RFC 0005 B2 IMPL completion, #699)."""
    return {
        "schema_version": 4,
        "ticket_id": "GEN-stage-complete",
        "status": "stage_complete",
        "stage_reached": "stage2_impl",
        "scope": {
            "tier": "small",
            "files": 3,
            "lines_estimate": 60,
            "lines_actual": 55,
            "forbidden_touched": False,
        },
        "plan_source": "github_issue_existing",
        "branch": "dev/gen-stage-complete",
        "worktree_path": "/tmp/wt/gen-stage-complete",
        "fork_point_sha": "deadbeef",
        "commits": ["sha-a", "sha-b"],
        "pr": None,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "HIGH",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "PROCEED",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": None,
        "next_actions": [],
    }


class TestStageComplete:
    """RFC 0005 B2 stage_complete status (#699) — PR-less intermediate stage success.

    Existing validators already constrain stage_complete to (pr=null,
    blocker=null, no wait_for_ci) because those checks key on status != "shipped"
    and status != "blocked".  No new validator code is required.
    """

    def test_stage_complete_validates_ok(self) -> None:
        """stage_complete with pr=None, blocker=None, no wait_for_ci passes."""
        result = AutoDevResult.model_validate(_stage_complete_payload())
        assert result.status == "stage_complete"
        assert result.pr is None
        assert result.blocker is None
        assert "wait_for_ci" not in result.next_actions

    def test_stage_complete_parses_via_parse_stdout(self) -> None:
        """parse_stdout accepts stage_complete sentinel end-to-end."""
        result = parse_stdout(_wrap_sentinel(_stage_complete_payload()))
        assert isinstance(result, AutoDevResult)
        assert result.status == "stage_complete"

    def test_stage_complete_with_pr_set_raises(self) -> None:
        """stage_complete + non-null pr violates the §3.3 pr-iff-shipped invariant."""
        p = _stage_complete_payload()
        p["pr"] = {
            "number": 42,
            "url": "https://github.com/foo/bar/pull/42",
            "auto_merge": True,
            "base": "main",
        }
        with pytest.raises(ValidationError, match="pr must be null"):
            AutoDevResult.model_validate(p)

    def test_stage_complete_with_wait_for_ci_raises(self) -> None:
        """stage_complete + wait_for_ci violates §4.3 wait_for_ci-iff-shipped."""
        p = _stage_complete_payload()
        p["next_actions"] = ["wait_for_ci"]
        with pytest.raises(ValidationError, match="wait_for_ci"):
            AutoDevResult.model_validate(p)

    def test_stage_complete_in_stage_success_statuses(self) -> None:
        """stage_complete must be in STAGE_SUCCESS_STATUSES so Rule 3 triggers."""
        assert "stage_complete" in STAGE_SUCCESS_STATUSES

    def test_stage_complete_accepted_at_v2(self) -> None:
        """stage_complete accepted under all supported schema versions (#699)."""
        p = {**_stage_complete_payload(), "schema_version": 2}
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "stage_complete"

    def test_stage_complete_accepted_at_v3(self) -> None:
        """stage_complete is accepted under schema_version=3."""
        p = {**_stage_complete_payload(), "schema_version": 3}
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "stage_complete"


# ---------------------------------------------------------------------------
# is_documented_example — placeholder detection (GitHub #591)
# ---------------------------------------------------------------------------


def _documented_example_payload() -> dict[str, Any]:
    """Payload matching the illustrative example in the /auto-dev skill prompt."""
    return {
        "schema_version": 4,
        "ticket_id": "PROJ-1234",
        "status": "shipped",
        "stage_reached": "stage5_post_create",
        "scope": {
            "tier": "small",
            "files": 3,
            "lines_estimate": 42,
            "lines_actual": 47,
            "forbidden_touched": False,
        },
        "plan_source": "linear_existing",
        "branch": "dev/proj-1234-fix-login",
        "worktree_path": "~/.cw/wt/abc/auto-dev-proj-1234",
        "fork_point_sha": "abc1234",
        "commits": ["sha1", "sha2"],
        "pr": {
            "number": 42,
            "url": "https://github.com/.../pull/42",
            "auto_merge": True,
            "base": "main",
        },
        "review": {"must_fix_initial": 0, "should_fix": 1, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "MEDIUM",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "PROCEED",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": None,
        "next_actions": ["wait_for_ci"],
    }


# ---------------------------------------------------------------------------
# Issue #899 — merge_pending status (PR created, awaiting CI/merge gate)
# ---------------------------------------------------------------------------


def _merge_pending_payload() -> dict[str, Any]:
    """Minimal valid merge_pending payload (issue #899 — PR created, CI pending)."""
    return {
        "schema_version": 4,
        "ticket_id": "GEN-899",
        "status": "merge_pending",
        "stage_reached": "stage5_post_create",
        "scope": {
            "tier": "small",
            "files": 3,
            "lines_estimate": 60,
            "lines_actual": 58,
            "forbidden_touched": False,
        },
        "plan_source": "github_issue_existing",
        "branch": "dev/gen-899",
        "worktree_path": "/tmp/wt/gen-899",
        "fork_point_sha": "abc899",
        "commits": ["sha-x"],
        "pr": {
            "number": 101,
            "url": "https://github.com/org/repo/pull/101",
            "auto_merge": True,
            "base": "main",
        },
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "HIGH",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "PROCEED",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": None,
        "next_actions": [],
    }


class TestMergePending:
    """Issue #899 — merge_pending: PR created but awaiting CI/merge gate."""

    def test_valid_merge_pending_parses(self) -> None:
        result = AutoDevResult.model_validate(_merge_pending_payload())
        assert result.status == "merge_pending"
        assert result.pr is not None
        assert result.pr.number == 101
        assert result.blocker is None

    def test_merge_pending_rejects_null_pr(self) -> None:
        """merge_pending requires a non-null pr — PR must have been created."""
        p = _merge_pending_payload()
        p["pr"] = None
        with pytest.raises(ValidationError, match="pr must be non-null"):
            AutoDevResult.model_validate(p)

    def test_merge_pending_rejects_nonnull_blocker(self) -> None:
        """merge_pending must not carry a blocker (not a blocked state)."""
        p = _merge_pending_payload()
        p["blocker"] = {"stage": "stage5_post_create", "reason": "ci_pending"}
        with pytest.raises(ValidationError, match="blocker must be null"):
            AutoDevResult.model_validate(p)

    def test_merge_pending_in_salvage_terminal_statuses(self) -> None:
        """Reconciler must not re-dispatch a merge_pending worker (#899)."""
        assert "merge_pending" in SALVAGE_TERMINAL_STATUSES

    def test_merge_pending_not_in_stage_failure_statuses(self) -> None:
        """merge_pending is not a failure — it has a valid PR."""
        assert "merge_pending" not in STAGE_FAILURE_STATUSES

    def test_merge_pending_parse_stdout_roundtrip(self) -> None:
        p = _merge_pending_payload()
        stdout = f"<<<AUTO_DEV_RESULT\n{json.dumps(p)}\nAUTO_DEV_RESULT>>>"
        result = parse_stdout(stdout)
        assert isinstance(result, AutoDevResult)
        assert result.status == "merge_pending"
        assert result.pr is not None
        assert result.pr.url == "https://github.com/org/repo/pull/101"

    def test_blocked_with_pr_coerces_to_merge_pending(self) -> None:
        """Parse-boundary coerce: status=blocked + non-null pr → merge_pending.

        This is the regression case from #899: FINALIZE created a PR but then
        blocked (CI pending). The emitted sentinel had status=blocked+non-null pr
        which the validator rejected, recording the task as failed even with a
        green, mergeable PR. After coerce, the result is merge_pending and the
        PR url is preserved.
        """
        p = _blocked_payload()
        # Inject a non-null pr as FINALIZE would when PR was already created.
        p["pr"] = {
            "number": 898,
            "url": "https://github.com/org/repo/pull/898",
            "auto_merge": True,
            "base": "main",
        }
        stdout = f"<<<AUTO_DEV_RESULT\n{json.dumps(p)}\nAUTO_DEV_RESULT>>>"
        result = parse_stdout(stdout)
        assert isinstance(result, AutoDevResult), (
            f"Expected AutoDevResult but got {result!r} — "
            "blocked+pr should coerce to merge_pending, not validation_failed"
        )
        assert result.status == "merge_pending"
        assert result.pr is not None
        assert result.pr.url == "https://github.com/org/repo/pull/898"
        assert result.blocker is None

    def test_blocked_with_pr_coerce_logs_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The coerce emits a warning so operators can see the conversion."""
        p = _blocked_payload()
        p["pr"] = {
            "number": 10,
            "url": "https://github.com/org/repo/pull/10",
            "auto_merge": False,
            "base": "main",
        }
        stdout = f"<<<AUTO_DEV_RESULT\n{json.dumps(p)}\nAUTO_DEV_RESULT>>>"
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            parse_stdout(stdout)
        assert any("merge_pending" in r.message for r in caplog.records)

    def test_blocked_without_pr_stays_blocked(self) -> None:
        """A normal blocked sentinel (null pr) must NOT be coerced to merge_pending."""
        p = _blocked_payload()
        assert p["pr"] is None
        result = AutoDevResult.model_validate(p)
        assert result.status == "blocked"

    def test_blocked_with_pr_downgrade_applied_not_coerced(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """blocked+pr+downgrade_applied=True must skip coercion (§5.1 guard).

        §5.1 rejects downgrade_applied=True with any status other than
        review_pending_approval. Coercing to merge_pending would swap one
        validation_failed for another. The guard must skip the coercion,
        preserving the original error path.
        """
        p = _blocked_payload()
        p["pr"] = {
            "number": 10,
            "url": "https://github.com/org/repo/pull/10",
            "auto_merge": False,
            "base": "main",
        }
        p["health"]["downgrade_applied"] = True
        stdout = f"<<<AUTO_DEV_RESULT\n{json.dumps(p)}\nAUTO_DEV_RESULT>>>"
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            result = parse_stdout(stdout)
        assert not isinstance(result, AutoDevResult), (
            "blocked+pr+downgrade_applied=True must NOT coerce to merge_pending"
        )
        assert any("downgrade_applied" in r.message for r in caplog.records)


def test_is_documented_example_returns_true_for_placeholder() -> None:
    """The documented example payload (pr=42, PROJ-1234, dev/proj-1234-...) → True."""
    result = AutoDevResult.model_validate(_documented_example_payload())
    assert is_documented_example(result)


def test_is_documented_example_returns_false_for_real_result_with_pr42() -> None:
    """Real result with pr=42 but different ticket_id/branch → False."""
    # _shipped_payload: pr.number=42 but ticket_id="GEN-1234", branch="dev/gen-1234-..."
    result = AutoDevResult.model_validate(_shipped_payload())
    assert not is_documented_example(result)


def test_is_documented_example_returns_false_for_non_example() -> None:
    """A normal shipped result with unrelated ticket/branch/pr → False."""
    p = {
        **_documented_example_payload(),
        "ticket_id": "MYPROJ-99",
        "branch": "dev/myproj-99-some-feature",
        "pr": {
            "number": 99,
            "url": "https://github.com/org/repo/pull/99",
            "auto_merge": False,
            "base": "main",
        },
    }
    result = AutoDevResult.model_validate(p)
    assert not is_documented_example(result)


# ---------------------------------------------------------------------------
# _is_placeholder_sentinel_text — raw-text placeholder detection (GitHub #1266)
# ---------------------------------------------------------------------------

_VERBATIM_IMPL_EXAMPLE_BLOCK = (
    "<<<AUTO_DEV_RESULT\n"
    "{\n"
    '  "schema_version": 4,\n'
    '  "ticket_id": "<ticket-id>",\n'
    '  "status": "<stage_complete | blocked>",\n'
    '  "stage_reached": "stage2_impl",\n'
    '  "scope": {"tier": "<small|large>", "files": 0, "lines_estimate": 0,'
    ' "lines_actual": 0, "forbidden_touched": false},\n'
    '  "plan_source": "<github_issue_existing | generated | free_text | none>",\n'
    '  "branch": "<branch-name>",\n'
    '  "worktree_path": "<session worktree path>",\n'
    '  "fork_point_sha": "<fork point sha>",\n'
    '  "commits": ["<sha1>", "<sha2>"],\n'
    '  "pr": null,\n'
    '  "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},\n'
    '  "health": {\n'
    '    "lowest_agent_confidence": "<HIGH|MEDIUM|LOW>",\n'
    '    "any_incomplete_risk": false,\n'
    '    "shortcuts": [],\n'
    '    "recommendation": "PROCEED",\n'
    '    "downgrade_applied": false,\n'
    '    "fix_loop_escalated": false\n'
    "  },\n"
    '  "friction_highlights": [],\n'
    '  "ambiguities": [],\n'
    '  "blocker": null,\n'
    '  "prior_pr_warnings": [],\n'
    '  "next_actions": []\n'
    "}\n"
    "AUTO_DEV_RESULT>>>"
)


def test_is_placeholder_sentinel_text_true_for_both_placeholders() -> None:
    """Raw block text with placeholder ticket_id and status -> True."""
    raw = '{"ticket_id": "<ticket-id>", "status": "<stage_complete | blocked>"}'
    assert _is_placeholder_sentinel_text(raw)


def test_is_placeholder_sentinel_text_false_for_real_status_only() -> None:
    """Placeholder ticket_id but a real (non-placeholder) status -> False.

    Guards the AND combinator: both keys must be placeholders, not just one.
    """
    raw = '{"ticket_id": "<ticket-id>", "status": "stage_complete"}'
    assert not _is_placeholder_sentinel_text(raw)


def test_is_placeholder_sentinel_text_false_for_real_ticket_id_only() -> None:
    """Real ticket_id but a placeholder status -> False.

    Mirror of the real-status-only case above: guards the AND combinator in
    the other direction. Without this, a mutant that applied the status
    regex to both operands (silently dropping the ticket_id check) would
    still pass every other test in this section.
    """
    raw = '{"ticket_id": "774", "status": "<stage_complete | blocked>"}'
    assert not _is_placeholder_sentinel_text(raw)


def test_is_placeholder_sentinel_text_false_for_real_sentinel() -> None:
    """A genuine stage_complete payload -> False."""
    raw = _wrap_sentinel(_stage_complete_payload())
    assert not _is_placeholder_sentinel_text(raw)


def test_is_placeholder_sentinel_text_true_for_verbatim_impl_example() -> None:
    """The verbatim auto-dev-impl.md Stage 2 Completion block -> True.

    Pins the acceptance criterion's literal text (GitHub #1266); also
    exercises the doc file's actual whitespace ("ticket_id": "<..." with a
    space after the colon).
    """
    assert _is_placeholder_sentinel_text(_VERBATIM_IMPL_EXAMPLE_BLOCK)


class TestReviewDeferred:
    """Issue #917 — Review.deferred field (count of deferred findings)."""

    def test_review_deferred_defaults_to_zero_when_omitted(self) -> None:
        """Omitting `deferred` defaults to 0 (backward-compatible)."""
        review = Review(must_fix_initial=0, should_fix=1, fix_cycles_used=0)
        assert review.deferred == 0

    def test_review_deferred_parses_explicit_value(self) -> None:
        """An explicit `deferred` value round-trips."""
        review = Review.model_validate(
            {
                "must_fix_initial": 2,
                "should_fix": 1,
                "fix_cycles_used": 1,
                "deferred": 3,
            }
        )
        assert review.deferred == 3


class TestReviewHadRealCommit:
    """Issue #1723 — Review.had_real_commit field (fix-loop no-op-flake detection)."""

    def test_review_had_real_commit_defaults_unknown(self) -> None:
        """Omitting `had_real_commit` defaults to the named `unknown` (#1745)."""
        review = Review(must_fix_initial=0, should_fix=0, fix_cycles_used=0)
        assert review.had_real_commit == "unknown"

    @pytest.mark.parametrize("outcome", get_args(RealCommitOutcome))
    def test_review_had_real_commit_round_trips(self, outcome: str) -> None:
        """Every named outcome round-trips through dump/validate and JSON."""
        review = Review.model_validate(
            {
                "must_fix_initial": 0,
                "should_fix": 0,
                "fix_cycles_used": 0,
                "had_real_commit": outcome,
            }
        )
        dumped = review.model_dump()
        assert dumped["had_real_commit"] == outcome
        assert Review.model_validate(dumped).had_real_commit == outcome
        reloaded = Review.model_validate_json(review.model_dump_json())
        assert reloaded.had_real_commit == outcome

    def test_old_payload_without_key_round_trips_as_unknown(self) -> None:
        """Acceptance 1: a pre-#1745 payload omitting the key reads `unknown`
        through both the sentinel parser and the model, and re-serializes as a
        string rather than `null`."""
        payload = _shipped_payload()
        assert "had_real_commit" not in payload["review"]
        parsed = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(parsed, AutoDevResult)
        assert parsed.review.had_real_commit == "unknown"
        validated = AutoDevResult.model_validate(payload)
        assert validated.review.had_real_commit == "unknown"
        wire = json.loads(validated.model_dump_json())
        assert wire["review"]["had_real_commit"] == "unknown"
        restored = AutoDevResult.model_validate_json(validated.model_dump_json())
        assert restored.review.had_real_commit == "unknown"

    @pytest.mark.parametrize(
        ("legacy", "expected"),
        [(True, "committed"), (False, "no_op"), (None, "unknown")],
        ids=["true", "false", "null"],
    )
    def test_legacy_bool_or_null_maps_to_named_outcome(
        self, legacy: bool | None, expected: str
    ) -> None:
        """Legacy `true`/`false`/`null` payloads are accepted on read only."""
        review = Review.model_validate(
            {
                "must_fix_initial": 0,
                "should_fix": 0,
                "fix_cycles_used": 1,
                "had_real_commit": legacy,
            }
        )
        assert review.had_real_commit == expected
        assert json.loads(review.model_dump_json())["had_real_commit"] == expected

    @pytest.mark.parametrize("junk", ["maybe", 1, "true"], ids=["maybe", "int", "str"])
    def test_junk_outcome_is_rejected(self, junk: object) -> None:
        """Only bools (never `1`) and the three names are accepted."""
        with pytest.raises(ValidationError, match="had_real_commit"):
            Review.model_validate(
                {
                    "must_fix_initial": 0,
                    "should_fix": 0,
                    "fix_cycles_used": 0,
                    "had_real_commit": junk,
                }
            )


class TestOperatorUnavailableBlockerReasons:
    """RFC 0011 A1 — distinct `awaiting_operator` park class (issue #1155).

    OPERATOR_UNAVAILABLE_BLOCKER_REASONS tags blocker reasons that mean "we
    can't reach the operator/a dependency right now", not "this leg is
    broken" -- a distinct axis from FINALIZE_REGRESS_BLOCKER_REASONS.
    """

    def test_operator_unavailable_reasons_frozenset_members(self) -> None:
        assert (
            frozenset(
                {
                    "push_auth_failed",
                    "operator_unavailable",
                    "dependency_unmerged",
                    IMPL_COMMENTS_UNREADABLE_AFTER_REGRESS_BLOCKER_REASON,
                    "confirm_backend_unavailable",
                }
            )
            == OPERATOR_UNAVAILABLE_BLOCKER_REASONS
        )

    def test_operator_unavailable_reasons_excluded_from_finalize_regress(
        self,
    ) -> None:
        assert "push_auth_failed" not in FINALIZE_REGRESS_BLOCKER_REASONS
        assert "operator_unavailable" not in FINALIZE_REGRESS_BLOCKER_REASONS

    def test_dependency_unmerged_excluded_from_finalize_regress(self) -> None:
        assert "dependency_unmerged" not in FINALIZE_REGRESS_BLOCKER_REASONS

    def test_dependency_unmerged_is_known_blocker_reason(self) -> None:
        assert is_known_blocker_reason("dependency_unmerged")

    def test_impl_comments_unreadable_after_regress_is_known_blocker_reason(
        self,
    ) -> None:
        assert is_known_blocker_reason(
            IMPL_COMMENTS_UNREADABLE_AFTER_REGRESS_BLOCKER_REASON
        )

    def test_finalize_regress_blocker_reasons_unchanged(self) -> None:
        assert frozenset({"agent_block"}) == FINALIZE_REGRESS_BLOCKER_REASONS

    def test_blocked_operator_unavailable_round_trips_without_bump(self) -> None:
        """A blocked+operator_unavailable blocker round-trips without a schema bump."""
        p = _blocked_payload()
        p["blocker"]["reason"] = "operator_unavailable"
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.blocker is not None
        assert result.blocker.reason == "operator_unavailable"
        assert result.schema_version == p["schema_version"]

    def test_blocked_dependency_unmerged_round_trips_without_bump(self) -> None:
        """A blocked+dependency_unmerged blocker round-trips without a schema bump."""
        p = _blocked_payload()
        p["blocker"]["reason"] = "dependency_unmerged"
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.blocker is not None
        assert result.blocker.reason == "dependency_unmerged"
        assert result.schema_version == p["schema_version"]

    def test_blocked_impl_comments_unreadable_after_regress_round_trips_without_bump(
        self,
    ) -> None:
        """A blocked+impl_comments_unreadable_after_regress blocker round-trips
        without a schema bump (#2415)."""
        p = _blocked_payload()
        p["blocker"]["reason"] = IMPL_COMMENTS_UNREADABLE_AFTER_REGRESS_BLOCKER_REASON
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.blocker is not None
        assert (
            result.blocker.reason
            == IMPL_COMMENTS_UNREADABLE_AFTER_REGRESS_BLOCKER_REASON
        )
        assert result.schema_version == p["schema_version"]


class TestAutomergeNotArmedBlockerReason:
    """#1140 — `automerge_not_armed` is a bare open-enum blocker.reason.

    No cw-side routing: not in FINALIZE_REGRESS_BLOCKER_REASONS (a locked
    push key or a failed automerge arm isn't fixed by re-running impl), and
    not in OPERATOR_UNAVAILABLE_BLOCKER_REASONS (this is a producer-side
    verification gap, not operator/dependency unavailability). It must also
    round-trip as `status: "blocked"` even with a populated `pr_info` key,
    because the sentinel deliberately omits the canonical `pr` key (sets it
    to null) to dodge `_coerce_blocked_with_pr`'s merge_pending rewrite.
    """

    def test_automerge_not_armed_excluded_from_finalize_regress(self) -> None:
        assert "automerge_not_armed" not in FINALIZE_REGRESS_BLOCKER_REASONS

    def test_automerge_not_armed_excluded_from_operator_unavailable(self) -> None:
        assert "automerge_not_armed" not in OPERATOR_UNAVAILABLE_BLOCKER_REASONS

    def test_blocked_automerge_not_armed_round_trips_with_pr_info_not_coerced(
        self,
    ) -> None:
        p = _blocked_payload()
        p["stage_reached"] = "stage5_post_create"
        p["pr"] = None
        p["pr_info"] = {
            "number": 42,
            "url": "https://github.com/example/example/pull/42",
            "auto_merge": False,
            "base": "main",
        }
        p["blocker"]["stage"] = "stage5_post_create"
        p["blocker"]["reason"] = "automerge_not_armed"
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.status == "blocked"
        assert result.blocker is not None
        assert result.blocker.reason == "automerge_not_armed"


class TestGateTimeoutBlockerReason:
    """#1432 / #3372 / #3380 -- `gate_timeout` as a top-level blocker.reason
    on both finalize paths, and the create path's dirty-tree fallback that
    stays `agent_block`.

    Reuse path (#3372): headless finalize Step 4c.6 emits a top-level
    `blocker.reason: "gate_timeout"` when a reuse-path quality gate call is
    cut off at its foreground ceiling. That reason parks the row
    BLOCKED_ON_USER at FINALIZE and is deliberately absent from both
    FINALIZE_REGRESS_BLOCKER_REASONS and OPERATOR_UNAVAILABLE_BLOCKER_REASONS
    (same precedent as automerge_not_armed, not push_auth_failed).

    Create path (#3380, #4049): finalize's create-path gate-timeout classifier
    emits the same top-level reason when a cut-off /prep-pr Step 7 gate or
    Step 8 ship-it pre-PR gate is what stopped the run before a PR existed,
    however the stop was reported, at `stage4b_pr_create` with `pr: null` and
    no `pr_info`. On a dirty worktree the run falls through the "Any other
    agent BLOCK" gate-collapse row (docs/headless-contract.md Sec 2), so the
    top-level blocker.reason is "agent_block".
    """

    def test_constant_value_and_registration(self) -> None:
        assert GATE_TIMEOUT_BLOCKER_REASON == "gate_timeout"
        assert GATE_TIMEOUT_BLOCKER_REASON in KNOWN_BLOCKER_REASONS

    def test_finalize_regress_set_is_exactly_agent_block(self) -> None:
        assert frozenset({"agent_block"}) == FINALIZE_REGRESS_BLOCKER_REASONS

    def test_gate_timeout_excluded_from_finalize_regress(self) -> None:
        assert GATE_TIMEOUT_BLOCKER_REASON not in FINALIZE_REGRESS_BLOCKER_REASONS

    def test_gate_timeout_excluded_from_operator_unavailable(self) -> None:
        assert GATE_TIMEOUT_BLOCKER_REASON not in OPERATOR_UNAVAILABLE_BLOCKER_REASONS

    def test_blocked_gate_timeout_round_trips_as_open_enum(self) -> None:
        """The reuse-path top-level `gate_timeout` (#3372) parses cleanly as
        an open-enum string with no schema_version bump.
        """
        p = _blocked_payload()
        p["blocker"]["reason"] = GATE_TIMEOUT_BLOCKER_REASON
        p["blocker"]["details"] = (
            "Step 4c.6 reuse-path quality gate timeout: gate mypy was cut off "
            "by the executor's foreground timeout (foreground ceiling 600s)"
        )
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.blocker is not None
        assert result.blocker.reason == GATE_TIMEOUT_BLOCKER_REASON

    def test_create_path_gate_timeout_with_no_pr_info_round_trips(self) -> None:
        """The create-path promotion (#3380) parses at `stage4b_pr_create`
        with `pr: null` and no `pr_info` key at all.
        """
        p = _blocked_payload()
        p["stage_reached"] = "stage4b_pr_create"
        p["blocker"]["stage"] = "stage4b_pr_create"
        p["blocker"]["reason"] = GATE_TIMEOUT_BLOCKER_REASON
        p["blocker"]["details"] = (
            "Step 4c create path: /prep-pr Step 7 quality gate timeout: gate "
            "mypy was cut off by the executor's foreground timeout"
        )
        assert "pr_info" not in p
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.pr is None
        assert result.stage_reached == "stage4b_pr_create"
        assert result.blocker is not None
        assert result.blocker.stage == "stage4b_pr_create"
        assert result.blocker.reason == GATE_TIMEOUT_BLOCKER_REASON

    def test_create_path_dirty_tree_fallback_stays_agent_block_and_regress_eligible(
        self,
    ) -> None:
        """Create path, dirty worktree: the create-path gate-timeout
        classifier (#3380, #4049) does not promote, so the cut-off gate
        collapses through the generic "Any other agent BLOCK" row and
        blocker.reason is the literal "agent_block" -- a member of
        FINALIZE_REGRESS_BLOCKER_REASONS and therefore regress-eligible.
        """
        p = _blocked_payload()
        p["blocker"]["reason"] = "agent_block"
        p["blocker"]["details"] = (
            "gate: mypy | foreground ceiling 600s exceeded; backgrounded; "
            "poll ceiling 1800s elapsed with no completion notification"
        )
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.blocker is not None
        assert result.blocker.reason == "agent_block"
        assert "mypy" in result.blocker.details
        assert result.blocker.reason in FINALIZE_REGRESS_BLOCKER_REASONS


class TestGateNotRunBlockerReason:
    """`gate_not_run` as a top-level blocker.reason: a gate job that was not
    run (lost three times, errored three times, or cut off on a host without
    the job runner). Mirrors TestGateTimeoutBlockerReason; `gate_timeout`
    stays registered for stored rows.
    """

    def test_constant_value_and_registration(self) -> None:
        assert GATE_NOT_RUN_BLOCKER_REASON == "gate_not_run"
        assert GATE_NOT_RUN_BLOCKER_REASON in KNOWN_BLOCKER_REASONS
        assert GATE_TIMEOUT_BLOCKER_REASON in KNOWN_BLOCKER_REASONS

    def test_gate_not_run_excluded_from_finalize_regress(self) -> None:
        assert GATE_NOT_RUN_BLOCKER_REASON not in FINALIZE_REGRESS_BLOCKER_REASONS

    def test_gate_not_run_excluded_from_operator_unavailable(self) -> None:
        assert GATE_NOT_RUN_BLOCKER_REASON not in OPERATOR_UNAVAILABLE_BLOCKER_REASONS

    def test_blocked_gate_not_run_round_trips_as_open_enum(self) -> None:
        """The reuse-path `gate_not_run` parses with no schema_version bump."""
        p = _blocked_payload()
        p["blocker"]["reason"] = GATE_NOT_RUN_BLOCKER_REASON
        p["blocker"]["details"] = (
            "Step 4c.6 reuse-path gate job not run: gate mypy, "
            "CW_GATE_JOB_NOT_RUN gate=mypy lost=3"
        )
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.blocker is not None
        assert result.blocker.reason == GATE_NOT_RUN_BLOCKER_REASON

    def test_create_path_gate_not_run_with_no_pr_info_round_trips(self) -> None:
        """The create-path park parses at `stage4b_pr_create` with `pr: null`
        and no `pr_info` key at all.
        """
        p = _blocked_payload()
        p["stage_reached"] = "stage4b_pr_create"
        p["blocker"]["stage"] = "stage4b_pr_create"
        p["blocker"]["reason"] = GATE_NOT_RUN_BLOCKER_REASON
        p["blocker"]["details"] = (
            "Step 4c create path: /prep-pr Step 7 gate job not run: gate mypy"
        )
        assert "pr_info" not in p
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.pr is None
        assert result.stage_reached == "stage4b_pr_create"
        assert result.blocker is not None
        assert result.blocker.stage == "stage4b_pr_create"
        assert result.blocker.reason == GATE_NOT_RUN_BLOCKER_REASON


class TestReviewAgentsRun:
    """#1237 — Review.agents_run field (count of reviewer agents that ran)."""

    def test_agents_run_defaults_to_zero_when_omitted(self) -> None:
        review = Review(must_fix_initial=0, should_fix=0, fix_cycles_used=0)
        assert review.agents_run == 0

    def test_agents_run_parses_explicit_value(self) -> None:
        review = Review.model_validate(
            {
                "must_fix_initial": 1,
                "should_fix": 0,
                "fix_cycles_used": 0,
                "agents_run": 4,
            }
        )
        assert review.agents_run == 4


class TestReviewRejectedCount:
    """#2000 — Review.rejected_count / rejected_count_by_severity.

    The counts an orchestrator reading ONLY the terminal ``AUTO_DEV_RESULT``
    sentinel needs in order to tell "nothing was found" apart from "findings
    were mechanically deleted before anyone looked at them".

    #2098: both fields default to ``None`` ("producer did not report"), not
    ``0``/``{}`` — a defaulted ``0`` is indistinguishable from a
    producer-confirmed "nothing rejected" and silently reintroduces the exact
    omitted-vs-zero ambiguity this field exists to resolve, one level up.
    """

    def test_rejected_count_defaults_to_none_when_omitted(self) -> None:
        review = Review(must_fix_initial=0, should_fix=0, fix_cycles_used=0)
        assert review.rejected_count is None
        assert review.rejected_count_by_severity is None

    def test_rejected_count_parses_explicit_value(self) -> None:
        review = Review.model_validate(
            {
                "must_fix_initial": 1,
                "should_fix": 0,
                "fix_cycles_used": 0,
                "rejected_count": 4,
                "rejected_count_by_severity": {"SHOULD_FIX": 3, "NIT": 1},
            }
        )
        assert review.rejected_count == 4
        assert review.rejected_count_by_severity == {"SHOULD_FIX": 3, "NIT": 1}

    def test_rejected_count_parses_explicit_zero(self) -> None:
        # A producer-confirmed zero is distinct from an omitted field — both
        # must round-trip as their own value, not collapse to the same thing.
        review = Review.model_validate(
            {
                "must_fix_initial": 0,
                "should_fix": 0,
                "fix_cycles_used": 0,
                "rejected_count": 0,
                "rejected_count_by_severity": {},
            }
        )
        assert review.rejected_count == 0
        assert review.rejected_count_by_severity == {}


class TestReviewDowngradedDispositionCount:
    """#2009 — Review.downgraded_disposition_count.

    The same quantity as ``ReviewVerdict.downgraded_disposition_count`` (the
    number of ``"fixed"`` claims Step 3c's ``cw review verify-fixes`` walked
    back to ``"dropped"``), threaded into the terminal sentinel so an
    orchestrator reading only ``AUTO_DEV_RESULT`` sees it. Follows the #2098
    convention: ``None`` means "producer did not report", ``0`` is a
    producer-confirmed zero, and the two never collapse.
    """

    def test_defaults_to_none_when_omitted(self) -> None:
        review = Review(must_fix_initial=0, should_fix=0, fix_cycles_used=0)
        assert review.downgraded_disposition_count is None

    def test_parses_explicit_value(self) -> None:
        review = Review.model_validate(
            {
                "must_fix_initial": 1,
                "should_fix": 0,
                "fix_cycles_used": 1,
                "downgraded_disposition_count": 2,
            }
        )
        assert review.downgraded_disposition_count == 2

    def test_parses_explicit_zero(self) -> None:
        review = Review.model_validate(
            {
                "must_fix_initial": 0,
                "should_fix": 0,
                "fix_cycles_used": 0,
                "downgraded_disposition_count": 0,
            }
        )
        assert review.downgraded_disposition_count == 0

    def test_round_trips_through_json(self) -> None:
        review = Review(
            must_fix_initial=1,
            should_fix=0,
            fix_cycles_used=1,
            downgraded_disposition_count=3,
        )
        restored = Review.model_validate_json(review.model_dump_json())
        assert restored.downgraded_disposition_count == 3


class TestReviewOperatorConstraintsSource:
    """#3055 (RFC 0018 S3) — Review.operator_constraints_source.

    Additive and optional: ``None`` means "the producer did not report it" and
    is omitted on dump, so every existing sentinel shape is byte-identical. No
    ``schema_version`` bump.
    """

    def test_defaults_to_none_and_is_omitted_on_dump(self) -> None:
        review = Review(must_fix_initial=0, should_fix=0, fix_cycles_used=0)

        assert review.operator_constraints_source is None
        assert "operator_constraints_source" not in review.model_dump()
        assert "operator_constraints_source" not in review.model_dump(mode="json")

    @pytest.mark.parametrize("source", list(OperatorConstraintsSource))
    def test_round_trips_through_json(self, source: OperatorConstraintsSource) -> None:
        review = Review(
            must_fix_initial=1,
            should_fix=0,
            fix_cycles_used=1,
            operator_constraints_source=source,
        )

        dumped = review.model_dump(mode="json")
        restored = Review.model_validate_json(review.model_dump_json())

        assert dumped["operator_constraints_source"] == source.value
        assert restored.operator_constraints_source is source

    def test_five_values(self) -> None:
        assert {s.value for s in OperatorConstraintsSource} == {
            "comment",
            "row",
            "comment_and_row",
            "none",
            "tracker_unreadable",
        }

    def test_rejects_unknown_value(self) -> None:
        with pytest.raises(ValidationError):
            Review.model_validate(
                {
                    "must_fix_initial": 0,
                    "should_fix": 0,
                    "fix_cycles_used": 0,
                    "operator_constraints_source": "bogus",
                }
            )

    def test_schema_version_is_unchanged(self) -> None:
        assert AUTO_DEV_RESULT_CURRENT_SCHEMA_VERSION == 9

    def test_tracker_tool_unavailable_is_a_known_reason(self) -> None:
        assert "tracker_tool_unavailable" in KNOWN_BLOCKER_REASONS
        assert is_known_blocker_reason("tracker_tool_unavailable")


class TestReviewReviewedSha:
    """#2123 — Review.reviewed_sha, the sha the review actually ran against.

    Advisory optional field on the #2000/#2098 precedent: ``None`` means "the
    producer did not report this", never "it matched". The dispatch-side gate
    (``review_artifacts_stale``) treats the omitted case as fail-closed, so
    the default must stay distinguishable from a real value here.
    """

    def test_reviewed_sha_defaults_to_none_when_omitted(self) -> None:
        review = Review(must_fix_initial=0, should_fix=0, fix_cycles_used=0)
        assert review.reviewed_sha is None

    def test_reviewed_sha_round_trips_a_concrete_sha(self) -> None:
        sha = "0123456789abcdef0123456789abcdef01234567"
        review = Review(
            must_fix_initial=0, should_fix=0, fix_cycles_used=0, reviewed_sha=sha
        )
        dumped = review.model_dump()
        assert dumped["reviewed_sha"] == sha
        assert Review.model_validate(dumped).reviewed_sha == sha

    def test_reviewed_sha_parses_from_a_raw_sentinel_payload(self) -> None:
        review = Review.model_validate(
            {
                "must_fix_initial": 1,
                "should_fix": 0,
                "fix_cycles_used": 1,
                "reviewed_sha": "deadbeef",
            }
        )
        assert review.reviewed_sha == "deadbeef"

    def test_pre_2000_payload_without_rejected_count_parses_unchanged(self) -> None:
        # Backward compatibility, proven rather than asserted in prose: the
        # shipped-payload helper's "review" dict omits both new fields, exactly
        # like every pre-#2000 producer's does.
        result = parse_stdout(_wrap_sentinel(_shipped_payload()))
        assert isinstance(result, AutoDevResult)
        assert result.review.rejected_count is None
        assert result.review.rejected_count_by_severity is None

    def test_rejected_count_survives_auto_dev_result_round_trip(self) -> None:
        payload = _shipped_payload()
        payload["review"] = {
            "must_fix_initial": 0,
            "should_fix": 1,
            "fix_cycles_used": 0,
            "rejected_count": 2,
            "rejected_count_by_severity": {"SHOULD_FIX": 2},
        }
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, AutoDevResult)
        assert result.review.rejected_count == 2
        assert result.review.rejected_count_by_severity == {"SHOULD_FIX": 2}


class TestSchemaVersionV5:
    """#1237 — schema_version 5 is a supported version."""

    def test_v5_in_supported_versions(self) -> None:
        assert 5 in SUPPORTED_SCHEMA_VERSIONS

    def test_v5_payload_parses(self) -> None:
        payload = _shipped_payload()
        payload["schema_version"] = 5
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, AutoDevResult)
        assert result.schema_version == 5


class TestSchemaVersionV9:
    """#1745 — v9 retypes `review.had_real_commit` to a named tri-state.

    The one-version look-ahead (v10) and two-ahead rejection (v11) are covered
    by `TestSchemaVersionSkew`, which keys off `max(SUPPORTED_SCHEMA_VERSIONS)`.
    """

    def test_v9_payload_with_committed_review_parses(self) -> None:
        payload = _shipped_payload()
        payload["schema_version"] = 9
        payload["review"]["had_real_commit"] = "committed"
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, AutoDevResult)
        assert result.schema_version == 9
        assert result.review.had_real_commit == "committed"

    def test_v8_payload_with_legacy_bool_maps_to_named_outcome(self) -> None:
        payload = _shipped_payload()
        payload["schema_version"] = 8
        payload["review"]["had_real_commit"] = False
        result = parse_stdout(_wrap_sentinel(payload))
        assert isinstance(result, AutoDevResult)
        assert result.review.had_real_commit == "no_op"

    def test_contract_doc_records_v9_retype_and_restart_caveat(self) -> None:
        """Version-history row 9, Note A18 and the §8 rollout exception all
        name the retype, and A18 carries the serve-loop restart caveat."""
        from tests._shared.workflow_text import _REPO_ROOT

        doc = (_REPO_ROOT / "docs" / "headless-contract.md").read_text(encoding="utf-8")
        row_start = doc.index("\n| 9 |")
        row = doc[row_start + 1 : doc.index("\n", row_start + 1)]
        assert "had_real_commit" in row
        note_start = doc.index("**Note (A18, #1745):**")
        note = doc[note_start : doc.index("\n\n", note_start)]
        assert "restart `cw dev-queue serve`" in note
        rollout = doc[doc.index("**Cross-version status compatibility:**") :]
        rollout = rollout[: rollout.index("\n")]
        assert "had_real_commit" in rollout


# ---------------------------------------------------------------------------
# warned_blocks dedup (issue #1247) — repeated polls of an unresolved
# malformed sentinel must not re-log the identical WARNING every poll.
# ---------------------------------------------------------------------------


class TestWarnedBlocksDedup:
    """A caller-owned ``warned_blocks`` set dedups repeated ``_log.warning``
    calls for the same (unchanging) transcript text across repeated
    ``parse_stdout`` invocations (issue #1247).
    """

    def test_malformed_json_dedup_warns_once_with_shared_set(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        text = "<<<AUTO_DEV_RESULT\n{not json,,,}\nAUTO_DEV_RESULT>>>\n"
        warned_blocks: set[str] = set()
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            result1 = parse_stdout(text, warned_blocks=warned_blocks)
            result2 = parse_stdout(text, warned_blocks=warned_blocks)
        assert isinstance(result1, BlockedResult)
        assert isinstance(result2, BlockedResult)
        matching = [
            rec for rec in caplog.records if "did not parse as JSON" in rec.message
        ]
        assert len(matching) == 1

    def test_malformed_json_no_dedup_by_default(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        text = "<<<AUTO_DEV_RESULT\n{not json,,,}\nAUTO_DEV_RESULT>>>\n"
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            parse_stdout(text)
            parse_stdout(text)
        matching = [
            rec for rec in caplog.records if "did not parse as JSON" in rec.message
        ]
        assert len(matching) == 2

    def test_dedup_distinguishes_different_block_content(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        text_a = "<<<AUTO_DEV_RESULT\n{not json,,,}\nAUTO_DEV_RESULT>>>\n"
        text_b = "<<<AUTO_DEV_RESULT\n{also not json!!!}\nAUTO_DEV_RESULT>>>\n"
        warned_blocks: set[str] = set()
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            parse_stdout(text_a, warned_blocks=warned_blocks)
            parse_stdout(text_b, warned_blocks=warned_blocks)
        matching = [
            rec for rec in caplog.records if "did not parse as JSON" in rec.message
        ]
        assert len(matching) == 2

    def test_schema_version_unsupported_dedup(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        payload = _shipped_payload()
        payload["schema_version"] = 99
        text = _wrap_sentinel(payload)
        warned_blocks: set[str] = set()
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            result1 = parse_stdout(text, warned_blocks=warned_blocks)
            result2 = parse_stdout(text, warned_blocks=warned_blocks)
        assert isinstance(result1, BlockedResult)
        assert isinstance(result2, BlockedResult)
        matching = [rec for rec in caplog.records if "unsupported" in rec.message]
        assert len(matching) == 1

    def test_validation_failed_dedup(self, caplog: pytest.LogCaptureFixture) -> None:
        payload = _shipped_payload()
        payload["pr"] = None  # shipped requires pr -> ValidationError
        text = _wrap_sentinel(payload)
        warned_blocks: set[str] = set()
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            result1 = parse_stdout(text, warned_blocks=warned_blocks)
            result2 = parse_stdout(text, warned_blocks=warned_blocks)
        assert isinstance(result1, BlockedResult)
        assert isinstance(result2, BlockedResult)
        matching = [
            rec for rec in caplog.records if "failed model validation" in rec.message
        ]
        assert len(matching) == 1

    def test_loose_fallback_dedup(self, caplog: pytest.LogCaptureFixture) -> None:
        payload = _shipped_payload()
        body = json.dumps(payload)
        text = f"narrative\n\n```json\n{body}\n```\n"
        warned_blocks: set[str] = set()
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            result1 = parse_stdout(text, warned_blocks=warned_blocks)
            result2 = parse_stdout(text, warned_blocks=warned_blocks)
        assert isinstance(result1, AutoDevResult)
        assert isinstance(result2, AutoDevResult)
        matching = [rec for rec in caplog.records if "loose fallback" in rec.message]
        assert len(matching) == 1

    def test_distinct_fields_sharing_a_template_both_warn_on_same_block(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Two distinct ``_filter_empty_string_items`` calls (``commits`` and
        ``friction_highlights``) share one log message template. Both must
        still surface on the very first parse of a single block — the dedup
        key must not collide across different args for the same template.
        """
        payload = _shipped_payload()
        payload["commits"] = ["sha1", ""]
        payload["friction_highlights"] = ["", "real note"]
        text = _wrap_sentinel(payload)
        warned_blocks: set[str] = set()
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            result = parse_stdout(text, warned_blocks=warned_blocks)
        assert isinstance(result, AutoDevResult)
        matching = [
            rec
            for rec in caplog.records
            if "empty/whitespace-only string" in rec.message
        ]
        assert len(matching) == 2
        assert any("commits" in rec.message for rec in matching)
        assert any("friction_highlights" in rec.message for rec in matching)


# ---------------------------------------------------------------------------
# parse_last_block -- last block wins, earlier blocks tolerated (GitHub #2490)
# ---------------------------------------------------------------------------


def _wrap_two(first: dict[str, Any], second: dict[str, Any]) -> str:
    return _wrap_sentinel(first) + "\nand then, finally:\n" + _wrap_sentinel(second)


def test_parse_last_block_takes_last_of_several_complete_blocks() -> None:
    """parse_stdout refuses two blocks; parse_last_block takes the last (#2490)."""
    text = _wrap_two(_blocked_payload("earlier_stage"), _merge_gate_payload())

    assert isinstance(parse_stdout(text), BlockedResult)
    result = parse_last_block(text)

    assert isinstance(result, AutoDevResult)
    assert result.status == "merge_gate_blocked"
    assert result.stage_reached == "stage4a_merge_gate"


def test_parse_last_block_single_block_matches_parse_stdout() -> None:
    text = _wrap_sentinel(_blocked_payload())

    assert parse_last_block(text) == parse_stdout(text)


def test_parse_last_block_returns_none_without_a_complete_block() -> None:
    assert parse_last_block("no sentinel here") is None
    assert parse_last_block('<<<AUTO_DEV_RESULT\n{"status": "blocked"}') is None


def test_parse_last_block_skips_unresolved_placeholder_block() -> None:
    placeholder = _blocked_payload()
    placeholder["ticket_id"] = "<ticket-id>"
    placeholder["status"] = "<stage_complete | blocked>"

    assert parse_last_block(_wrap_sentinel(placeholder)) is None


def test_parse_last_block_skips_documented_example() -> None:
    assert parse_last_block(_wrap_sentinel(_documented_example_payload())) is None


def test_parse_last_block_returns_blocked_result_for_unusable_last_block() -> None:
    """An unusable LAST block is reported, never replaced by an earlier valid one."""
    text = (
        _wrap_sentinel(_blocked_payload())
        + "\n<<<AUTO_DEV_RESULT\n{oops\nAUTO_DEV_RESULT>>>"
    )

    result = parse_last_block(text)

    assert isinstance(result, BlockedResult)
    assert result.blocker.reason == BLOCKER_REASON_NO_RESULT_EMITTED


def _placeholder_payload() -> dict[str, Any]:
    payload = _blocked_payload()
    payload["ticket_id"] = "<ticket-id>"
    payload["status"] = "<stage_complete | blocked>"
    return payload


def test_parse_last_block_real_block_followed_by_template_in_one_text() -> None:
    """[real][quoted template] in ONE text: the real result is not lost (#2490)."""
    text = _wrap_sentinel(_merge_gate_payload()) + _wrap_sentinel(
        _placeholder_payload()
    )

    result = parse_last_block(text)

    assert isinstance(result, AutoDevResult)
    assert result.status == "merge_gate_blocked"


def test_parse_last_block_real_block_followed_by_documented_example() -> None:
    text = _wrap_sentinel(_merge_gate_payload()) + _wrap_sentinel(
        _documented_example_payload()
    )

    result = parse_last_block(text)

    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "GEN-4"


def test_parse_last_block_real_status_with_angle_ticket_id_is_parsed() -> None:
    """Only a payload with BOTH fields templated is a placeholder."""
    payload = _blocked_payload()
    payload["ticket_id"] = "<x>"

    result = parse_last_block(_wrap_sentinel(payload))

    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "<x>"


def test_parse_last_block_templated_status_with_real_ticket_is_reported() -> None:
    """The reverse: a real ticket with a templated status is a parse failure."""
    payload = _blocked_payload()
    payload["status"] = "<stage_complete | blocked>"

    result = parse_last_block(_wrap_sentinel(payload))

    assert isinstance(result, BlockedResult)
    assert result.blocker.reason == BLOCKER_REASON_STATUS_UNKNOWN


def test_parse_last_block_ticket_filter_skips_other_tickets_blocks() -> None:
    """With *ticket_id*, a block claiming another ticket is skipped entirely."""
    text = _wrap_sentinel(_blocked_payload()) + _wrap_sentinel(_merge_gate_payload())

    result = parse_last_block(text, ticket_id="GEN-7")

    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "GEN-7"


def test_parse_last_block_ticket_filter_is_none_when_every_block_is_foreign() -> None:
    text = _wrap_sentinel(_blocked_payload()) + _wrap_sentinel(_merge_gate_payload())

    assert parse_last_block(text, ticket_id="GEN-404") is None


def _blocked_payload_for(ticket_id: str) -> dict[str, Any]:
    payload = _blocked_payload()
    payload["ticket_id"] = ticket_id
    return payload


@pytest.mark.parametrize(
    ("claimed", "task_id", "accepted"),
    [
        ("940", "940", True),
        ("#940", "940", True),
        ("GH-940", "940", True),
        ("gh-940", "940", True),
        ("941", "940", False),
        ("0940", "940", False),
        ("##940", "940", False),
        ("GH-941", "940", False),
        ("GEN-7", "GEN-7", True),
        ("#GEN-7", "GEN-7", False),
        ("gen-7", "GEN-7", False),
        ("GH-GEN-7", "GEN-7", False),
        ("GH-940", "GH-940", True),
        ("940", "GH-940", False),
    ],
)
def test_parse_last_block_ticket_identity_form_rule(
    claimed: str, task_id: str, accepted: bool
) -> None:
    """Exact equality; a bare numeric task id also accepts ``#N`` / ``GH-N`` claims."""
    result = parse_last_block(
        _wrap_sentinel(_blocked_payload_for(claimed)), ticket_id=task_id
    )

    assert (result is not None) is accepted


def test_parse_last_block_logs_a_block_discarded_for_a_ticket_mismatch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    text = _wrap_sentinel(_blocked_payload_for("941"))

    with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
        parse_last_block(text, ticket_id="940")

    [record] = caplog.records
    assert "'941'" in record.getMessage()
    assert "'940'" in record.getMessage()


def test_parse_last_block_does_not_log_for_a_matching_ticket(
    caplog: pytest.LogCaptureFixture,
) -> None:
    text = _wrap_sentinel(_blocked_payload_for("#940"))

    with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
        parse_last_block(text, ticket_id="940")

    assert caplog.records == []


def test_parse_last_block_ticket_filter_ignores_a_foreign_malformed_block() -> None:
    foreign_broken = _merge_gate_payload()
    foreign_broken["status"] = "no_such_status"
    text = _wrap_sentinel(_blocked_payload()) + _wrap_sentinel(foreign_broken)

    result = parse_last_block(text, ticket_id="GEN-7")

    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "GEN-7"


def test_parse_last_block_with_no_readable_ticket_counts_as_the_callers() -> None:
    """A block whose ticket cannot be read cannot be shown foreign: fail safe."""
    text = (
        _wrap_sentinel(_blocked_payload())
        + "\n<<<AUTO_DEV_RESULT\n{oops\nAUTO_DEV_RESULT>>>"
    )

    result = parse_last_block(text, ticket_id="GEN-7")

    assert isinstance(result, BlockedResult)


def _elided_block(ticket_id: str) -> str:
    """A quoted block with a ``...`` elision: undecodable, but it names its ticket."""
    return (
        '<<<AUTO_DEV_RESULT\n{"schema_version": 4, "ticket_id": "'
        f'{ticket_id}", "status": "blocked", ...}}\nAUTO_DEV_RESULT>>>'
    )


def test_parse_last_block_undecodable_sibling_block_is_skipped_by_its_claim() -> None:
    """A quoted sibling block that does not decode is still another ticket's."""
    text = _wrap_sentinel(_blocked_payload()) + _elided_block("GEN-4")

    result = parse_last_block(text, ticket_id="GEN-7")

    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "GEN-7"


def test_parse_last_block_undecodable_block_for_this_ticket_stays_the_final_word() -> (
    None
):
    text = _wrap_sentinel(_merge_gate_payload()) + _elided_block("GEN-7")

    result = parse_last_block(text, ticket_id="GEN-7")

    assert isinstance(result, BlockedResult)
    assert result.blocker.reason == BLOCKER_REASON_NO_RESULT_EMITTED


# ---------------------------------------------------------------------------
# parse_last_block_in_chunks -- the rules over a stream of chunks (GitHub #2490)
# ---------------------------------------------------------------------------

_PROSE_MARKER_MENTION = "I emitted the <<<AUTO_DEV_RESULT>>> sentinel above."


def _real_block() -> str:
    return _wrap_sentinel(_blocked_payload())


@pytest.mark.parametrize(
    "later_chunk",
    [
        _PROSE_MARKER_MENTION,
        "ended with a bare marker <<<AUTO_DEV_RESULT>>>",
        "trailing <<<AUTO_DEV_RESULT",
        "<<<AUTO_DEV_RESULT\n",
    ],
    ids=["prose", "bare-close-marker", "nothing-after-marker", "marker-then-newline"],
)
def test_chunks_a_later_marker_mention_does_not_replace_the_real_block(
    later_chunk: str,
) -> None:
    """A marker that does not start a payload is a mention, not a truncated frame."""
    result = parse_last_block_in_chunks([_real_block(), later_chunk], ticket_id="GEN-7")

    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "GEN-7"


def test_chunks_a_marker_mention_in_the_same_chunk_as_the_block_changes_nothing() -> (
    None
):
    chunk = _real_block() + _PROSE_MARKER_MENTION

    result = parse_last_block_in_chunks([chunk], ticket_id="GEN-7")

    assert isinstance(result, AutoDevResult)


@pytest.mark.parametrize(
    "truncated",
    [
        '<<<AUTO_DEV_RESULT\n{"schema_version": 4, "tick',
        '<<<AUTO_DEV_RESULT>>>\n{"schema_version": 4, "tick',
        '<<<AUTO_DEV_RESULT\n```json\n{"schema_version": 4',
    ],
    ids=["plain", "close-marker-spelling", "fenced"],
)
def test_chunks_a_truncated_final_frame_is_unusable_not_the_earlier_block(
    truncated: str,
) -> None:
    result = parse_last_block_in_chunks([_real_block(), truncated], ticket_id="GEN-7")

    assert isinstance(result, BlockedResult)
    assert result.blocker.reason == BLOCKER_REASON_NO_RESULT_EMITTED


def test_chunks_a_truncated_frame_followed_by_a_marker_mention_is_still_unusable() -> (
    None
):
    chunks = [
        _real_block(),
        '<<<AUTO_DEV_RESULT\n{"schema_version": 4, "tick',
        _PROSE_MARKER_MENTION,
    ]

    result = parse_last_block_in_chunks(chunks, ticket_id="GEN-7")

    assert isinstance(result, BlockedResult)
    assert result.blocker.reason == BLOCKER_REASON_NO_RESULT_EMITTED


def test_chunks_a_frame_split_at_the_marker_line_is_joined() -> None:
    body = json.dumps(_merge_gate_payload())
    chunks = ["narrative\n<<<AUTO_DEV_RESULT\n", f"{body}\nAUTO_DEV_RESULT>>>\n"]

    result = parse_last_block_in_chunks(chunks, ticket_id="GEN-4")

    assert isinstance(result, AutoDevResult)
    assert result.status == "merge_gate_blocked"


def test_chunks_a_foreign_block_split_across_chunks_falls_back_to_the_real_one() -> (
    None
):
    """The joined frame is another ticket's: the chunk scan's pick stands."""
    foreign = _wrap_sentinel(_merge_gate_payload())
    cut = len(foreign) // 2

    result = parse_last_block_in_chunks(
        [_real_block(), foreign[:cut], foreign[cut:]], ticket_id="GEN-7"
    )

    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "GEN-7"


def test_chunks_none_for_ticket_id_disables_the_identity_check() -> None:
    result = parse_last_block_in_chunks([_real_block()], ticket_id=None)

    assert isinstance(result, AutoDevResult)


def _fenced(payload: dict[str, Any]) -> str:
    return f"```json\n{json.dumps(payload)}\n```"


def test_chunks_loose_fenced_payload_matches_parse_stdout() -> None:
    """Parity with ``parse_stdout``'s #337 loose-fence fallback."""
    fenced = f"narrative\n{_fenced(_blocked_payload())}\n"

    via_stdout = parse_stdout(fenced)
    via_chunks = parse_last_block_in_chunks([fenced], ticket_id=None)

    assert isinstance(via_stdout, AutoDevResult)
    assert via_chunks == via_stdout


def test_chunks_loose_fence_without_status_and_schema_is_not_a_result() -> None:
    chunks = ['```json\n{"unrelated": 1}\n```']

    assert parse_last_block_in_chunks(chunks, ticket_id=None) is None


def test_chunks_text_with_no_block_or_fence_is_none() -> None:
    assert parse_last_block_in_chunks(["no fence"], ticket_id=None) is None


def test_chunks_loose_fenced_documented_example_is_skipped() -> None:
    chunks = [_fenced(_documented_example_payload())]

    assert parse_last_block_in_chunks(chunks, ticket_id=None) is None


def test_chunks_loose_fenced_block_for_another_ticket_is_skipped() -> None:
    chunks = [_fenced(_merge_gate_payload())]

    assert parse_last_block_in_chunks(chunks, ticket_id="GEN-7") is None


# ---------------------------------------------------------------------------
# parse_last_block warned_blocks passthrough + parse_last_block_per_chunk
# (GitHub #2515)
# ---------------------------------------------------------------------------

_MALFORMED_BLOCK = "<<<AUTO_DEV_RESULT\n{oops\nAUTO_DEV_RESULT>>>"
_JSON_PARSE_WARNING = "did not parse as JSON"


def _json_parse_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [rec.message for rec in caplog.records if _JSON_PARSE_WARNING in rec.message]


def test_parse_last_block_warned_blocks_dedups_a_repeated_malformed_block(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A caller-owned set dedups the malformed block's WARNING across calls."""
    warned: set[str] = set()

    with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
        first = parse_last_block(_MALFORMED_BLOCK, warned_blocks=warned)
        second = parse_last_block(_MALFORMED_BLOCK, warned_blocks=warned)

    assert isinstance(first, BlockedResult)
    assert isinstance(second, BlockedResult)
    assert len(_json_parse_warnings(caplog)) == 1
    assert warned


def test_parse_last_block_without_warned_blocks_warns_on_every_call(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
        parse_last_block(_MALFORMED_BLOCK)
        parse_last_block(_MALFORMED_BLOCK)

    assert len(_json_parse_warnings(caplog)) == 2


def test_parse_last_block_earlier_valid_block_adds_no_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Only the deciding (last) block is parsed, so the earlier one is silent."""
    text = _wrap_sentinel(_blocked_payload()) + _MALFORMED_BLOCK

    with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
        result = parse_last_block(text, warned_blocks=set())

    assert isinstance(result, BlockedResult)
    assert len(_json_parse_warnings(caplog)) == 1


def test_per_chunk_last_non_none_chunk_wins() -> None:
    chunks = [
        _wrap_sentinel(_blocked_payload()),
        "plain prose",
        _wrap_sentinel(_merge_gate_payload()),
    ]

    result = parse_last_block_per_chunk(chunks)

    assert isinstance(result, AutoDevResult)
    assert result.status == "merge_gate_blocked"


def test_per_chunk_a_chunk_with_two_blocks_yields_its_last_block() -> None:
    """The multi-block chunk no longer collapses to ``multiple_result_blocks``."""
    chunk = _wrap_two(_blocked_payload("earlier_stage"), _merge_gate_payload())

    result = parse_last_block_per_chunk([chunk])

    assert isinstance(result, AutoDevResult)
    assert result.status == "merge_gate_blocked"


def test_per_chunk_a_malformed_chunk_after_a_real_one_is_the_final_word() -> None:
    """No resurrection: a later unusable chunk beats an earlier valid one."""
    result = parse_last_block_per_chunk([_real_block(), _MALFORMED_BLOCK])

    assert isinstance(result, BlockedResult)
    assert result.blocker.reason == BLOCKER_REASON_NO_RESULT_EMITTED


@pytest.mark.parametrize(
    "later_chunk",
    [
        _wrap_sentinel(_placeholder_payload()),
        _wrap_sentinel(_documented_example_payload()),
    ],
    ids=["placeholder", "documented-example"],
)
def test_per_chunk_a_later_placeholder_or_example_chunk_keeps_the_real_result(
    later_chunk: str,
) -> None:
    result = parse_last_block_per_chunk([_real_block(), later_chunk])

    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "GEN-7"


def test_per_chunk_example_only_is_none() -> None:
    chunks = [_wrap_sentinel(_documented_example_payload())]

    assert parse_last_block_per_chunk(chunks) is None


def test_per_chunk_empty_iterable_is_none() -> None:
    assert parse_last_block_per_chunk([]) is None


def test_per_chunk_does_not_join_a_frame_split_across_chunks() -> None:
    """Intentional difference from ``parse_last_block_in_chunks``: no joining."""
    body = json.dumps(_merge_gate_payload())
    chunks = ["narrative\n<<<AUTO_DEV_RESULT\n", f"{body}\nAUTO_DEV_RESULT>>>\n"]

    assert parse_last_block_per_chunk(chunks) is None
    assert isinstance(parse_last_block_in_chunks(chunks, ticket_id=None), AutoDevResult)


def test_per_chunk_an_unclosed_trailing_frame_reads_as_none() -> None:
    """Unlike ``parse_last_block_in_chunks``, no ``BlockedResult`` for a cut frame."""
    truncated = '<<<AUTO_DEV_RESULT\n{"schema_version": 4, "tick'

    assert parse_last_block_per_chunk([truncated]) is None
    assert isinstance(
        parse_last_block_in_chunks([truncated], ticket_id=None), BlockedResult
    )


def test_per_chunk_an_unclosed_trailing_frame_keeps_the_earlier_real_result() -> None:
    truncated = '<<<AUTO_DEV_RESULT\n{"schema_version": 4, "tick'

    result = parse_last_block_per_chunk([_real_block(), truncated])

    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "GEN-7"


def test_per_chunk_ticket_id_filtering_is_honored() -> None:
    chunks = [_real_block(), _wrap_sentinel(_merge_gate_payload())]

    filtered = parse_last_block_per_chunk(chunks, ticket_id="GEN-7")
    unfiltered = parse_last_block_per_chunk(chunks)

    assert isinstance(filtered, AutoDevResult)
    assert filtered.ticket_id == "GEN-7"
    assert isinstance(unfiltered, AutoDevResult)
    assert unfiltered.ticket_id == "GEN-4"


def test_per_chunk_forwards_warned_blocks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    warned: set[str] = set()

    with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
        parse_last_block_per_chunk([_MALFORMED_BLOCK], warned_blocks=warned)
        parse_last_block_per_chunk([_MALFORMED_BLOCK], warned_blocks=warned)

    assert len(_json_parse_warnings(caplog)) == 1


# ---------------------------------------------------------------------------
# #2787 -- converge-to-clean review mode: Review fields + sentinel invariants
# ---------------------------------------------------------------------------

_CLEAN_SHA = "a" * 40
_CONVERGENCE_FIELDS = (
    "convergence_mode",
    "rounds_run",
    "converged",
    "final_round_clean_sha",
    "confirm_backend",
)


def _clean_review(**overrides: object) -> dict[str, object]:
    """A fully converged clean-mode ``review`` fragment, with overrides."""
    review: dict[str, object] = {
        "must_fix_initial": 1,
        "should_fix": 0,
        "fix_cycles_used": 2,
        "reviewed_sha": _CLEAN_SHA,
        "convergence_mode": "clean",
        "rounds_run": 3,
        "converged": True,
        "final_round_clean_sha": _CLEAN_SHA,
        "confirm_backend": "codex",
    }
    review.update(overrides)
    return review


class TestReviewConvergenceFields:
    """Review.convergence_mode / rounds_run / converged / final_round_clean_sha
    / confirm_backend: all None-means-not-reported (the #2098 precedent)."""

    def test_new_fields_default_to_none(self) -> None:
        review = Review(must_fix_initial=0, should_fix=0, fix_cycles_used=0)
        for name in _CONVERGENCE_FIELDS:
            assert getattr(review, name) is None

    def test_blocking_payload_dump_is_unchanged_in_meaning(self) -> None:
        """A blocking-mode review omits the fields; they round-trip as None."""
        review = Review.model_validate(
            {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0}
        )
        assert set(review.model_dump()) == {
            "must_fix_initial",
            "should_fix",
            "fix_cycles_used",
            "deferred",
            "agents_run",
            "had_real_commit",
            "rejected_count",
            "rejected_count_by_severity",
            "reviewed_sha",
            "downgraded_disposition_count",
        }
        restored = Review.model_validate_json(review.model_dump_json())
        assert restored == review

    def test_clean_payload_dump_carries_all_convergence_fields(self) -> None:
        """A clean-mode review serializes all five fields, null ones included."""
        review = Review.model_validate(
            _clean_review(
                confirm_backend=None, final_round_clean_sha=None, converged=False
            )
        )
        dumped = review.model_dump()
        assert set(_CONVERGENCE_FIELDS) <= set(dumped)
        assert dumped["convergence_mode"] == "clean"
        assert dumped["confirm_backend"] is None
        assert dumped["final_round_clean_sha"] is None
        assert set(_CONVERGENCE_FIELDS) <= set(json.loads(review.model_dump_json()))

    def test_converged_clean_review_round_trips(self) -> None:
        review = Review.model_validate(_clean_review())
        restored = Review.model_validate_json(review.model_dump_json())
        assert restored.converged is True
        assert restored.convergence_mode == "clean"
        assert restored.rounds_run == 3
        assert restored.final_round_clean_sha == _CLEAN_SHA
        assert restored.confirm_backend == "codex"

    def test_confirm_backend_none_opt_out_round_trips(self) -> None:
        """The explicit ``none`` opt-out stays visible on the sentinel."""
        review = Review.model_validate(_clean_review(confirm_backend="none"))
        restored = Review.model_validate_json(review.model_dump_json())
        assert restored.confirm_backend == "none"

    def test_converged_requires_clean_mode(self) -> None:
        with pytest.raises(ValidationError, match="converged"):
            Review.model_validate(_clean_review(convergence_mode="blocking"))

    def test_converged_requires_convergence_mode_present(self) -> None:
        with pytest.raises(ValidationError, match="converged"):
            Review.model_validate(_clean_review(convergence_mode=None))

    @pytest.mark.parametrize("sha", [None, "", "   "])
    def test_converged_requires_non_blank_final_round_clean_sha(
        self, sha: str | None
    ) -> None:
        with pytest.raises(ValidationError, match="final_round_clean_sha"):
            Review.model_validate(_clean_review(final_round_clean_sha=sha))

    def test_converged_requires_confirm_backend(self) -> None:
        with pytest.raises(ValidationError, match="confirm_backend"):
            Review.model_validate(_clean_review(confirm_backend=None))

    def test_final_round_clean_sha_must_equal_reviewed_sha(self) -> None:
        with pytest.raises(ValidationError, match="reviewed_sha"):
            Review.model_validate(_clean_review(final_round_clean_sha="b" * 40))

    def test_a_tolerated_merge_sentinel_needs_no_marker(self) -> None:
        """#2861: across a tolerated merge both shas are the older clean sha.

        HEAD moved past the clean round, but the sentinel still reports
        ``reviewed_sha == final_round_clean_sha`` (the reviewed commit), so the
        validator accepts it unchanged; the staleness gate derives the
        tolerance from the worktree ledger and git, never from the sentinel.
        """
        older = "c" * 40
        review = Review.model_validate(
            _clean_review(reviewed_sha=older, final_round_clean_sha=older)
        )
        assert review.converged is True
        assert review.reviewed_sha == review.final_round_clean_sha == older

    def test_final_round_clean_sha_without_reviewed_sha_is_allowed(self) -> None:
        review = Review.model_validate(_clean_review(reviewed_sha=None))
        assert review.final_round_clean_sha == _CLEAN_SHA

    def test_sha_mismatch_rejected_even_when_not_converged(self) -> None:
        with pytest.raises(ValidationError, match="reviewed_sha"):
            Review.model_validate(
                _clean_review(converged=False, final_round_clean_sha="b" * 40)
            )

    @pytest.mark.parametrize("mode", ["blocking", None])
    def test_confirm_backend_requires_clean_mode(self, mode: str | None) -> None:
        with pytest.raises(ValidationError, match="confirm_backend"):
            Review.model_validate(
                {
                    "must_fix_initial": 0,
                    "should_fix": 0,
                    "fix_cycles_used": 0,
                    "convergence_mode": mode,
                    "confirm_backend": "claude",
                }
            )

    @pytest.mark.parametrize("rounds", [0, -1])
    def test_rounds_run_must_be_at_least_one(self, rounds: int) -> None:
        with pytest.raises(ValidationError, match="rounds_run"):
            Review.model_validate(_clean_review(rounds_run=rounds))

    def test_unconverged_clean_review_is_valid(self) -> None:
        review = Review.model_validate(
            _clean_review(
                converged=False, final_round_clean_sha=None, confirm_backend=None
            )
        )
        assert review.converged is False


def _stage3_blocked_payload(reason: str, review: dict[str, object]) -> dict[str, Any]:
    p = _blocked_payload(reason)
    p["stage_reached"] = "stage3_review"
    p["blocker"]["stage"] = "stage3_review"
    p["review"] = review
    return p


def _stage3_success_payload(status: str, review: dict[str, object]) -> dict[str, Any]:
    p = (
        _review_pending_payload()
        if status == "review_pending_approval"
        else (_stage_complete_payload())
    )
    p["stage_reached"] = "stage3_review"
    p["review"] = review
    return p


class TestReviewConvergenceInvariants:
    """AutoDevResult._check_review_convergence (#2787)."""

    @pytest.mark.parametrize("status", ["review_pending_approval", "stage_complete"])
    @pytest.mark.parametrize("converged", [False, None])
    def test_clean_stage3_success_requires_converged_true(
        self, status: str, converged: bool | None
    ) -> None:
        review = _clean_review(
            converged=converged, final_round_clean_sha=None, confirm_backend=None
        )
        with pytest.raises(ValidationError, match="converged"):
            AutoDevResult.model_validate(_stage3_success_payload(status, review))

    @pytest.mark.parametrize("status", ["review_pending_approval", "stage_complete"])
    def test_clean_stage3_success_accepts_converged_true(self, status: str) -> None:
        result = AutoDevResult.model_validate(
            _stage3_success_payload(status, _clean_review())
        )
        assert result.review.converged is True

    @pytest.mark.parametrize("status", ["review_pending_approval", "stage_complete"])
    def test_blocking_stage3_success_unaffected(self, status: str) -> None:
        review: dict[str, object] = {
            "must_fix_initial": 1,
            "should_fix": 0,
            "fix_cycles_used": 1,
        }
        result = AutoDevResult.model_validate(_stage3_success_payload(status, review))
        assert result.review.convergence_mode is None

    @pytest.mark.parametrize(
        "reason", ["review_not_converging", "confirm_backend_unavailable"]
    )
    @pytest.mark.parametrize("converged", [False, None])
    def test_convergence_blockers_accept_unconverged(
        self,
        reason: str,
        converged: bool | None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        review = _clean_review(
            converged=converged, final_round_clean_sha=None, confirm_backend=None
        )
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            result = AutoDevResult.model_validate(
                _stage3_blocked_payload(reason, review)
            )
        assert result.blocker is not None
        assert result.blocker.reason == reason
        assert "blocker_reason_unknown" not in caplog.text

    @pytest.mark.parametrize(
        "reason", ["review_not_converging", "confirm_backend_unavailable"]
    )
    def test_convergence_blockers_reject_converged_true(self, reason: str) -> None:
        with pytest.raises(ValidationError, match="converged"):
            AutoDevResult.model_validate(
                _stage3_blocked_payload(reason, _clean_review())
            )

    def test_escalated_agent_block_from_confirm_failed_is_accepted(self) -> None:
        """``converge confirm-failed`` escalation: a stage3_review agent_block
        fragment with ``converged`` false."""
        review = _clean_review(
            converged=False, final_round_clean_sha=None, confirm_backend="codex"
        )
        result = AutoDevResult.model_validate(
            _stage3_blocked_payload("agent_block", review)
        )
        assert result.blocker is not None
        assert result.blocker.reason == "agent_block"
        assert result.review.converged is False

    def test_other_blocker_with_converged_true_is_not_rejected(self) -> None:
        """Only the two convergence blockers forbid ``converged: true``."""
        result = AutoDevResult.model_validate(
            _stage3_blocked_payload("review_blocked", _clean_review())
        )
        assert result.review.converged is True

    @pytest.mark.parametrize(
        "reason", ["review_not_converging", "confirm_backend_unavailable"]
    )
    def test_convergence_blocker_accepts_retry_eligible_without_delay(
        self, reason: str
    ) -> None:
        review = _clean_review(
            converged=False, final_round_clean_sha=None, confirm_backend=None
        )
        p = _stage3_blocked_payload(reason, review)
        p["blocker"]["retry_eligible"] = True
        p["blocker"]["retry_delay_seconds"] = None
        result = AutoDevResult.model_validate(p)
        assert result.blocker is not None
        assert result.blocker.retry_eligible is True
        assert result.blocker.retry_delay_seconds is None


class TestConvergenceBlockerVocabulary:
    def test_both_reasons_are_known(self) -> None:
        assert "review_not_converging" in KNOWN_BLOCKER_REASONS
        assert "confirm_backend_unavailable" in KNOWN_BLOCKER_REASONS
        assert is_known_blocker_reason("review_not_converging")
        assert is_known_blocker_reason("confirm_backend_unavailable")

    def test_confirm_backend_unavailable_is_operator_unavailable(self) -> None:
        assert "confirm_backend_unavailable" in OPERATOR_UNAVAILABLE_BLOCKER_REASONS
        assert "confirm_backend_unavailable" not in FINALIZE_REGRESS_BLOCKER_REASONS

    def test_review_not_converging_is_in_neither_set(self) -> None:
        assert "review_not_converging" not in OPERATOR_UNAVAILABLE_BLOCKER_REASONS
        assert "review_not_converging" not in FINALIZE_REGRESS_BLOCKER_REASONS


class TestReviewDebtUnfiledReason:
    """``review_debt_unfiled`` (#3041): a known, charged, non-hold reason."""

    def test_is_a_known_blocker_reason(self) -> None:
        assert "review_debt_unfiled" in KNOWN_BLOCKER_REASONS

    def test_is_not_an_operator_unavailable_hold(self) -> None:
        assert "review_debt_unfiled" not in OPERATOR_UNAVAILABLE_BLOCKER_REASONS


class TestAwaitingCiEvidenceBlockerReason:
    """#3618: `awaiting_ci_evidence` parks a finalize run waiting on CI.

    A new open-enum reason (no schema_version bump), outside the regress and
    operator-unavailable sets, kept in lockstep with the codex literal.
    """

    def test_constant_value_and_registration(self) -> None:
        assert AWAITING_CI_EVIDENCE_BLOCKER_REASON == "awaiting_ci_evidence"
        assert AWAITING_CI_EVIDENCE_BLOCKER_REASON in KNOWN_BLOCKER_REASONS

    def test_excluded_from_regress_and_operator_unavailable(self) -> None:
        assert frozenset({"agent_block"}) == FINALIZE_REGRESS_BLOCKER_REASONS
        assert (
            AWAITING_CI_EVIDENCE_BLOCKER_REASON
            not in OPERATOR_UNAVAILABLE_BLOCKER_REASONS
        )

    def test_codex_literal_is_in_lockstep(self) -> None:
        from cw.stage_verification.finalize_result import AWAITING_CI_EVIDENCE

        assert AWAITING_CI_EVIDENCE == AWAITING_CI_EVIDENCE_BLOCKER_REASON

    def test_blocked_sentinel_round_trips_with_pr_info(self) -> None:
        p = _blocked_payload()
        p["stage_reached"] = "stage5_post_create"
        p["pr"] = None
        p["pr_info"] = {
            "number": 42,
            "url": "https://github.com/example/example/pull/42",
            "auto_merge": False,
            "base": "main",
        }
        p["blocker"]["stage"] = "stage5_post_create"
        p["blocker"]["reason"] = AWAITING_CI_EVIDENCE_BLOCKER_REASON
        p["blocker"]["details"] = (
            "ci_evidence_pending: PR #42 (https://github.com/example/example/"
            "pull/42) at head " + "a" * 40 + ": gate mypy mapped to check ci is"
            " in_progress; cw did not arm auto-merge and did not run the gate"
            " locally."
        )
        result = parse_stdout(_wrap_sentinel(p))
        assert isinstance(result, AutoDevResult)
        assert result.blocker is not None
        assert result.blocker.reason == AWAITING_CI_EVIDENCE_BLOCKER_REASON


# --- reported comments (#4598) ---


def test_result_without_posted_ids_validates_unchanged() -> None:
    result = AutoDevResult.model_validate(_plan_pending_payload())
    assert result.posted_comment_ids == []
    assert result.post_failure_reason is None


def test_posted_ids_stringify_ints_and_drop_unusable_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A malformed id must not cost the session its whole result."""
    raw = ["IC_a", 900, " IC_b ", "IC_a", "", None, True, {"id": "x"}]
    with caplog.at_level(logging.WARNING):
        result = AutoDevResult.model_validate(
            _plan_pending_payload(posted_comment_ids=raw)
        )
    assert result.posted_comment_ids == ["IC_a", "900", "IC_b"]
    assert "posted_comment_ids" in caplog.text


@pytest.mark.parametrize("value", ["", "   ", None])
def test_blank_post_failure_reason_is_none(value: str | None) -> None:
    payload = _plan_pending_payload(post_failure_reason=value)
    assert AutoDevResult.model_validate(payload).post_failure_reason is None


def test_post_failure_reason_is_kept() -> None:
    payload = _plan_pending_payload(post_failure_reason="gh exited 1")
    result = AutoDevResult.model_validate(payload)
    assert result.post_failure_reason == "gh exited 1"


def test_wrongly_typed_report_fields_are_dropped_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = _plan_pending_payload(
        posted_comment_ids="IC_a", post_failure_reason=["gh exited 1"]
    )
    with caplog.at_level(logging.WARNING):
        result = AutoDevResult.model_validate(payload)
    assert result.posted_comment_ids == []
    assert result.post_failure_reason is None
    assert "posted_comment_ids is not a list" in caplog.text
    assert "post_failure_reason is not a string" in caplog.text
