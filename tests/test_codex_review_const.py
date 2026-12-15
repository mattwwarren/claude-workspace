"""Tests for cw.codex_review._const — reason vocabulary totality (#1236)."""

from __future__ import annotations

from pathlib import Path
from typing import get_args

import pytest

from cw.codex_review import (
    _CATEGORY_TO_REASON,
    _CODEX_FINALIZE_BLOCKED_NEXT_ACTIONS,
    _CODEX_REVIEW_BLOCKED_NEXT_ACTIONS,
    _TRANSIENT_FAILURE_REASONS,
    BACKEND_DOWN_REASONS,
    CODEX_ERROR,
    CODEX_FIX_CONSTRAINT_VIOLATION,
    CODEX_FIX_DIRTY_START,
    CODEX_FIX_GATE_FAILED,
    CODEX_FIX_GROWTH_BUDGET,
    CODEX_FIX_HOOK_FAILED,
    CODEX_INPUT_TOO_LARGE,
    CODEX_MAX_PROMPT_CHARS,
    CODEX_MODEL_CAPACITY,
    CODEX_USAGE_LIMIT,
    INPUT_SIZES_PATTERN,
    STAGE4A_MERGE_GATE,
    STAGE4B_PR_CREATE,
    STAGE5_POST_CREATE,
    format_input_sizes,
)
from cw.codex_review._const import (
    _AUDIT_ARGV_FLAGS,
    _EPHEMERAL_FLAG,
    _JSON_FLAG,
    _lean_profile_argv,
)
from cw.executor_diagnostics import ExecutorFailureCategory
from cw.review_engine.constants import (
    AGGREGATION_FAILED_REASONS,
    AGGREGATION_REASON_CODEX_USAGE_LIMIT,
)


def test_category_to_reason_mapping_is_total() -> None:
    """Every ExecutorFailureCategory member is a key in _CATEGORY_TO_REASON —
    guards the total-dict design decision against a future silent KeyError
    (item 5, #1330)."""
    for category in get_args(ExecutorFailureCategory):
        assert category in _CATEGORY_TO_REASON


def test_codex_review_blocked_next_actions_is_user_directed() -> None:
    """_CODEX_REVIEW_BLOCKED_NEXT_ACTIONS must satisfy schema.py's
    USER_DIRECTED_PREFIXES — it is the only escape hatch that lets a
    ``blocked``/terminal-reject AutoDevResult carry non-empty next_actions
    (#1835). A constant that drifts off this prefix would crash
    AutoDevResult construction at every codex_review blocked call site."""
    assert _CODEX_REVIEW_BLOCKED_NEXT_ACTIONS[0].startswith(
        ("user_resolve_", "user_decide_", "user_verify_")
    )


def test_codex_finalize_blocked_next_actions_is_user_directed() -> None:
    """#3062: the FINALIZE label must satisfy USER_DIRECTED_PREFIXES too."""
    assert _CODEX_FINALIZE_BLOCKED_NEXT_ACTIONS == [
        "user_resolve_codex_finalize_failure"
    ]
    assert _CODEX_FINALIZE_BLOCKED_NEXT_ACTIONS[0].startswith(
        ("user_resolve_", "user_decide_", "user_verify_")
    )


def test_finalize_stage_constants_are_the_wire_values() -> None:
    """#3062: the three StageReached constants codex FINALIZE owns."""
    assert STAGE4A_MERGE_GATE == "stage4a_merge_gate"
    assert STAGE4B_PR_CREATE == "stage4b_pr_create"
    assert STAGE5_POST_CREATE == "stage5_post_create"


def test_codex_model_capacity_is_transient() -> None:
    """#1836: a provider-capacity blip must be retry-eligible, not parked."""
    assert CODEX_MODEL_CAPACITY in _TRANSIENT_FAILURE_REASONS


def test_codex_usage_limit_is_transient_and_backend_down() -> None:
    """#4171: a usage limit resets on its own and says the backend is unusable."""
    assert CODEX_USAGE_LIMIT == "codex_usage_limit"
    assert CODEX_USAGE_LIMIT in _TRANSIENT_FAILURE_REASONS
    assert CODEX_USAGE_LIMIT in BACKEND_DOWN_REASONS
    assert AGGREGATION_REASON_CODEX_USAGE_LIMIT == CODEX_USAGE_LIMIT
    assert CODEX_USAGE_LIMIT in AGGREGATION_FAILED_REASONS


def test_codex_model_capacity_is_its_own_reason_code() -> None:
    """#1836: distinct from the generic CODEX_ERROR bucket, and never wired
    into _CATEGORY_TO_REASON — the override lives in _run_codex_role, so the
    fine-grained category taxonomy stays untouched."""
    assert CODEX_MODEL_CAPACITY != CODEX_ERROR
    assert CODEX_MODEL_CAPACITY not in _CATEGORY_TO_REASON.values()


_FIX_LOOP_GUARD_REASONS = (
    CODEX_FIX_DIRTY_START,
    CODEX_FIX_HOOK_FAILED,
    CODEX_FIX_GATE_FAILED,
    CODEX_FIX_GROWTH_BUDGET,
    CODEX_FIX_CONSTRAINT_VIOLATION,
)


def test_fix_loop_guard_reasons_are_distinct() -> None:
    """#2633: each new fix-loop guard parks under its own reason code."""
    assert len(set(_FIX_LOOP_GUARD_REASONS)) == len(_FIX_LOOP_GUARD_REASONS)


@pytest.mark.parametrize("reason", _FIX_LOOP_GUARD_REASONS)
def test_fix_loop_guard_reasons_are_operator_parks(reason: str) -> None:
    """#2633: a guard-rejected cycle needs an operator, never a blind retry,
    and is not a codex-invocation failure category."""
    assert reason not in _TRANSIENT_FAILURE_REASONS
    assert reason not in _CATEGORY_TO_REASON.values()


def test_codex_input_too_large_is_a_content_failure_not_an_outage() -> None:
    """#2864: a prompt-size rejection is exit 4 on a healthy backend.

    Not backend-down (so ``cw review confirm`` never reports it as an
    outage), not transient (the same input fails the same way on a retry),
    and not in the category mapping (it reclassifies ``nonzero_exit``).
    """
    assert CODEX_INPUT_TOO_LARGE not in BACKEND_DOWN_REASONS
    assert CODEX_INPUT_TOO_LARGE not in _TRANSIENT_FAILURE_REASONS
    assert CODEX_INPUT_TOO_LARGE not in _CATEGORY_TO_REASON.values()
    assert CODEX_INPUT_TOO_LARGE != CODEX_ERROR


def test_codex_max_prompt_chars_is_the_observed_limit() -> None:
    """#2864: the limit the codex backend reported (``max_chars 1048576``)."""
    assert CODEX_MAX_PROMPT_CHARS == 1_048_576


def test_input_sizes_format_round_trips_through_the_shared_pattern() -> None:
    """#2864: producers format and the CLI parses with one shared definition."""
    text = format_input_sizes(1379349, 1048576)
    assert text == "actual_chars=1379349 max_chars=1048576"
    match = INPUT_SIZES_PATTERN.search(f"role (codex_input_too_large): {text}")
    assert match is not None
    assert match.groups() == ("1379349", "1048576")


def test_audit_argv_flags_are_the_json_and_ephemeral_pair() -> None:
    assert _AUDIT_ARGV_FLAGS == (_JSON_FLAG, _EPHEMERAL_FLAG)
    assert _AUDIT_ARGV_FLAGS == ("--json", "--ephemeral")


@pytest.mark.parametrize(
    "module", ["codex_plan", "codex_impl", "codex_finalize", "tracker_io"]
)
def test_stage_argv_modules_keep_no_private_audit_flag_copy(module: str) -> None:
    """One definition of the pair (#3063): the stage builders import it."""
    source = (
        Path(__file__).resolve().parents[1] / "src" / "cw" / module / "_argv.py"
    ).read_text(encoding="utf-8")

    assert "_AUDIT_FLAGS" not in source
    assert '("--json", "--ephemeral")' not in source
    assert "_AUDIT_ARGV_FLAGS" in source


# The ten features verified on codex 0.167.0 (#1711), in the operator's order.
# Test-local on purpose: an independent copy, so a drift in src fails here.
_LEAN_FEATURES = [
    "hooks",
    "memories",
    "multi_agent",
    "multi_agent_v2",
    "plugins",
    "plugin_sharing",
    "browser_use",
    "browser_use_external",
    "browser_use_full_cdp_access",
    "computer_use",
]
#: #4253: starts at ``--strict-config``; ``--ignore-user-config`` is gone.
_LEAN_LITERAL = [
    "--strict-config",
    "-c",
    "project_doc_max_bytes=0",
    "-c",
    "mcp_servers={}",
    *[token for feature in _LEAN_FEATURES for token in ("--disable", feature)],
]


def test_lean_profile_argv_is_the_pinned_literal() -> None:
    argv = _lean_profile_argv()
    assert argv == _LEAN_LITERAL
    assert argv.count("--disable") == 10
    assert "personality" not in argv


def test_lean_profile_argv_never_repeats_the_exec_policy_flags() -> None:
    argv = _lean_profile_argv()
    assert "--sandbox" not in argv
    assert "--ignore-user-config" not in argv
    assert not any("approval_policy" in token for token in argv)


def test_lean_profile_argv_returns_a_fresh_list() -> None:
    _lean_profile_argv().append("--mutated")
    assert _lean_profile_argv() == _LEAN_LITERAL
