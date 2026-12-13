"""The context-narrowing fields gate nothing (RFC 0022 P2, R6, #4105).

``mcp_context_narrowing`` and ``skill_context_narrowing`` declare ability only.
The stage pre-flight, the executor and the dispatch tick must not read them,
and an unsupported harness must never park. Three checks pin that: a behavioral
sweep over every declared stage and every value pair, a static scan of the
pre-flight source, and a doctor check that a profiled client keeps its severity.
"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from cw.doctor.capabilities import _check_harness_capabilities
from cw.executor._capabilities import (
    CLAUDE_NATIVE_CAPABILITIES,
    CODEX_CAPABILITIES,
    LOCAL_CAPABILITIES,
    OPENCODE_CAPABILITIES,
)
from cw.models import LOCAL_BACKEND, OPENCODE_BACKEND, Stage
from cw.models.capabilities import ContextNarrowing, HarnessCapabilities, in_enum_order
from cw.models.worker_profile import WorkerProfile
from cw.stage_preflight import SpawnFacts, first_unmet
from tests._doctor_helpers import make_client, make_lane

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PREFLIGHT_DIR = _REPO_ROOT / "src" / "cw" / "stage_preflight"
_EXECUTOR_PREFLIGHT = _REPO_ROOT / "src" / "cw" / "executor" / "_preflight.py"
_NEW_NAMES = ("mcp_context_narrowing", "skill_context_narrowing", "ContextNarrowing")
_DECLARATIONS = (
    CLAUDE_NATIVE_CAPABILITIES,
    CODEX_CAPABILITIES,
    OPENCODE_CAPABILITIES,
    LOCAL_CAPABILITIES,
)
_PAIRS = list(itertools.product(ContextNarrowing, repeat=2))
_CASES = [
    (caps, stage) for caps in _DECLARATIONS for stage in in_enum_order(caps.stages)
]


def _varied(
    caps: HarnessCapabilities, mcp: ContextNarrowing, skill: ContextNarrowing
) -> HarnessCapabilities:
    """The real declaration with only the two new fields replaced."""
    return caps.model_copy(
        update={"mcp_context_narrowing": mcp, "skill_context_narrowing": skill}
    )


@pytest.mark.parametrize(("caps", "stage"), _CASES)
@pytest.mark.parametrize(("mcp", "skill"), _PAIRS)
def test_new_fields_do_not_change_the_pre_flight_verdict(
    caps: HarnessCapabilities,
    stage: Stage,
    mcp: ContextNarrowing,
    skill: ContextNarrowing,
) -> None:
    facts = SpawnFacts(
        stage=stage,
        clean_review=False,
        engine_refusal=None,
        feedback=False,
        adopted=False,
    )
    varied = first_unmet(_varied(caps, mcp, skill), facts)
    assert varied is None
    assert varied == first_unmet(caps, facts)


def test_preflight_source_never_reads_the_new_fields() -> None:
    files = [*sorted(_PREFLIGHT_DIR.glob("*.py")), _EXECUTOR_PREFLIGHT]
    relative = {path.relative_to(_REPO_ROOT).as_posix() for path in files}
    assert "src/cw/stage_preflight/decision.py" in relative
    offenders = [
        path.relative_to(_REPO_ROOT).as_posix()
        for path in files
        for name in _NEW_NAMES
        if name in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


@pytest.mark.parametrize(
    ("backend", "stage"),
    [(OPENCODE_BACKEND, Stage.PLAN), (LOCAL_BACKEND, Stage.IMPL)],
)
def test_profiled_unsupported_harness_keeps_its_severity(
    backend: str, stage: Stage
) -> None:
    def _check(profile: WorkerProfile | None) -> tuple[bool, bool, str]:
        lane = make_lane("default", executors={stage: backend}, stages=[stage])
        client = make_client(lane, name="client-a", profile=profile)
        (result,) = _check_harness_capabilities({"client-a": client})
        return result.ok, result.warn, result.detail

    plain_ok, _, _ = _check(None)
    ok, warn, detail = _check(WorkerProfile())
    assert ok is True
    assert warn is False
    assert ok == plain_ok
    assert "profile not supported" in detail
