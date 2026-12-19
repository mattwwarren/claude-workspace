"""Pins for the ``cw.review_engine`` package surface and import discipline."""

from __future__ import annotations

import subprocess
import sys

import cw.review_engine as package
from cw.review_engine.constants import (
    AGGREGATION_FAILED_REASONS,
    COMPLETION_FAILED_REASONS,
    ENGINE_AGGREGATOR_PREAMBLE,
    ENGINE_ARGS_PREFIX,
    ENGINE_MANIFEST_FILENAME,
    ENGINE_PREAMBLE,
    ENGINE_ROLE,
    ENGINE_ROLE_PREAMBLE,
    FRICTION,
    ROLE_FAILED_REASONS,
    ROUND_ID_RE,
    UNRESOLVABLE_CAUSES,
    EngineRoundFailure,
    EngineRouteRefusalCode,
    role_slug,
)

EXPECTED_ALL = {
    "ENGINE_ARGS_PREFIX",
    "ENGINE_PREAMBLE",
    "ENGINE_ROLE",
    "EngineRoundFailure",
    "EngineRouteError",
    "EngineRouteRefusal",
    "EngineRouteRefusalCode",
    "RoutedOutcome",
    "engine_document",
    "engine_finding_to_finding",
    "engine_route",
}
HEAVY = (
    "context",
    "skill",
    "materialize",
    "record",
    "validate",
    "manifest_source",
)
LIGHT = ("constants", "mapping", "route")
#: Light by import graph but imported by submodule path only (#3216).
LIGHT_NOT_REEXPORTED = ("aggregate",)


def test_all_is_pinned_to_exhaustive_set() -> None:
    assert set(package.__all__) == EXPECTED_ALL
    assert len(package.__all__) == len(EXPECTED_ALL)
    for name in package.__all__:
        assert hasattr(package, name)


def test_init_docstring_lists_light_and_heavy_modules() -> None:
    doc = package.__doc__ or ""

    for module in LIGHT:
        assert f"``{module}``" in doc
    for module in HEAVY:
        assert f"``{module}``" in doc
    for module in LIGHT_NOT_REEXPORTED:
        assert f"``{module}``" in doc


def test_aggregate_does_not_pull_heavy_modules() -> None:
    """#3216: ``aggregate`` stays light although it is not re-exported."""
    code = (
        "import sys; import cw.review_engine.aggregate; "
        "loaded = [m for m in ('cw.review_workspace', 'cw.review_convergence', "
        "'cw.dev_queue') if m in sys.modules]; "
        "print(loaded); sys.exit(1 if loaded else 0)"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_importing_package_does_not_pull_heavy_modules() -> None:
    code = (
        "import sys; import cw.review_engine; "
        "heavy = ['cw.review_engine.' + m for m in "
        f"{HEAVY!r}]; "
        "loaded = [m for m in heavy if m in sys.modules]; "
        "workspace = [m for m in ('cw.review_workspace', "
        "'cw.review_convergence', 'cw.dev_queue') if m in sys.modules]; "
        "print(loaded + workspace); sys.exit(1 if loaded or workspace else 0)"
    )

    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_friction_table_has_exactly_one_entry_per_failure() -> None:
    assert set(FRICTION) == set(EngineRoundFailure)
    assert len(FRICTION) == len(list(EngineRoundFailure))
    assert all(isinstance(text, str) and text for text in FRICTION.values())


def test_failure_and_refusal_vocabularies_are_pinned() -> None:
    assert {f.value for f in EngineRoundFailure} == {
        "engine_summary_invalid",
        "engine_coverage_incomplete",
        "engine_head_mismatch",
        "engine_no_summary",
        "engine_worktree_mutated",
        "engine_unresolvable",
        "engine_role_failed",
        "engine_aggregation_failed",
        "engine_completion_check_failed",
        "engine_turn_failed",
    }
    assert {r.value for r in EngineRouteRefusalCode} == {
        "engine_reject_forbidden",
        "engine_non_deferrable",
        "engine_must_fix_defer_requires_operator",
    }
    assert {
        "skill_not_found",
        "skill_unreadable",
        "materialize_failed",
        "default_branch_unresolved",
    } == UNRESOLVABLE_CAUSES


def test_constants_are_pinned() -> None:
    assert ENGINE_ROLE == "Repo Review Engine"
    assert ENGINE_ARGS_PREFIX == "cw-engine:"
    assert ROUND_ID_RE == r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
    assert ENGINE_PREAMBLE == (
        "This is a gate step. The worktree is read-only: do not edit, stage, "
        "commit, push or post anything. "
        "The summary file named in the args line is the only worktree "
        "output. Use only one private per-round directory outside the "
        "checkout and Git metadata for temporary evidence. Use the "
        "supplied scratch directory or create one if none was supplied. "
        "Clean up after the round. If unavailable, stop with "
        "engine_scratch_unavailable. "
        "Do not ask questions; report what you could not verify as "
        "coverage PARTIAL or FAILED."
    )


def test_codex_preambles_tell_the_turn_not_to_write() -> None:
    """#4253: cw passes no --sandbox, so neither preamble claims read-only."""
    for preamble in (ENGINE_ROLE_PREAMBLE, ENGINE_AGGREGATOR_PREAMBLE):
        assert "Do not write; cw verifies and refuses any change." in preamble
        assert "read-only" not in preamble


def test_codex_failure_reason_vocabularies_are_pinned() -> None:
    """#3216 (S7): the ``{reason}`` values of the two codex-only frictions."""
    assert {
        "codex_timeout",
        "codex_error",
        "codex_review_unparseable",
        "budget_exhausted",
        "failed_document",
        "unreviewed_shard",
    } == ROLE_FAILED_REASONS
    assert {
        "codex_timeout",
        "codex_error",
        "codex_model_capacity",
        "codex_input_too_large",
        "codex_usage_limit",
        "missing_output",
        "empty_output",
        "invalid_json",
        "schema_mismatch",
    } == AGGREGATION_FAILED_REASONS
    role = FRICTION[EngineRoundFailure.ENGINE_ROLE_FAILED]
    assert role.format(role="security", reason="codex_timeout") == (
        "engine_role_failed: security (codex_timeout)"
    )
    aggregation = FRICTION[EngineRoundFailure.ENGINE_AGGREGATION_FAILED]
    assert aggregation.format(reason="invalid_json") == (
        "engine_aggregation_failed: invalid_json"
    )


def test_completion_failure_reason_vocabulary_is_pinned() -> None:
    """#3885: the ``{reason}`` values of ``engine_completion_check_failed``."""
    assert {
        "checker_missing",
        "checker_not_executable",
        "checker_launch_failed",
        "checker_exit_nonzero",
        "checker_timeout",
        "extract_failed",
        "result_missing",
        "result_invalid",
        "status_failed",
        "worktree_mutated",
        "head_moved",
        "check_unverifiable",
    } == COMPLETION_FAILED_REASONS
    completion = FRICTION[EngineRoundFailure.ENGINE_COMPLETION_CHECK_FAILED]
    assert completion == "engine_completion_check_failed: {reason}"
    assert completion.format(reason="checker_timeout") == (
        "engine_completion_check_failed: checker_timeout"
    )


def test_role_slug_matches_the_codex_alias() -> None:
    from cw.codex_review import _slug

    assert _slug is role_slug
    assert role_slug("Code Quality Reviewer") == "code-quality-reviewer"
    assert role_slug("--a__b--") == "a-b"
    assert ENGINE_MANIFEST_FILENAME == "cw-engine.json"
