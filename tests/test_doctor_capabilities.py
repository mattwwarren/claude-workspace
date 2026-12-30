"""Tests for the ``harness-capabilities`` doctor check (#3708, RFC 0019 H2b #3744).

The declaration half. The tickets-binding reach half, which absorbed the
retired ``tracker-mcp`` check, is in ``tests/test_doctor_capabilities_reach.py``.
"""

from __future__ import annotations

import ast
import errno
import inspect
import logging
from pathlib import Path

import pytest

import cw.config
import cw.doctor as doctor_pkg
import cw.doctor.capabilities as cap_mod
import cw.worker_profile_launch as launch
from cw.doctor._shared import CheckResult, DoctorReport
from cw.doctor.capabilities import _check_harness_capabilities
from cw.doctor.core import _client_config_checks
from cw.models import CODEX_BACKEND, OPENCODE_BACKEND, Stage
from cw.models.bindings import Bindings
from cw.models.capabilities import ContextNarrowing
from cw.models.orchestrator_config.constants import CLAUDE_NATIVE_BACKEND
from cw.models.worker_profile import WorkerProfile
from tests._doctor_helpers import lane_on, make_client, make_lane
from tests._shared.bindings_builders import bindings_github_cli, bindings_linear_mcp
from tests._shared.claude_home_files import clear_host_mcp_overrides
from tests._shared.stage_preflight_builders import synthetic_capabilities

_CAVEAT = "static declaration; auth, env and headless load unverified"


@pytest.fixture(autouse=True)
def _no_host_mcp_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the host's managed MCP config and CLAUDE_CONFIG_DIR out (#4106)."""
    clear_host_mcp_overrides(monkeypatch)


def _result_for(backend: str) -> CheckResult:
    client = make_client(lane_on(backend), name="client-a")
    results = _check_harness_capabilities({"client-a": client})
    name = f"harness-capabilities/client-a/default/{backend}"
    (match,) = [r for r in results if r.name == name]
    return match


def test_one_result_per_client_lane_backend_and_never_warns() -> None:
    client = make_client(lane_on(CODEX_BACKEND), name="client-a")
    results = _check_harness_capabilities({"client-a": client})
    names = [r.name for r in results]
    assert len(names) == len(set(names))
    assert "harness-capabilities/client-a/default/codex" in names
    assert all(r.ok and not r.warn for r in results)


@pytest.mark.parametrize("backend", [CLAUDE_NATIVE_BACKEND, CODEX_BACKEND])
def test_a_backend_declaring_every_routed_stage_is_ok(backend: str) -> None:
    result = _result_for(backend)
    assert result.ok is True
    assert result.warn is False
    assert _CAVEAT in result.detail


@pytest.mark.parametrize("backend", [OPENCODE_BACKEND])
def test_a_routed_stage_the_backend_does_not_declare_fails(backend: str) -> None:
    """R8 (#3744): ``first_unmet`` would park it ``stage_unsupported``."""
    result = _result_for(backend)
    assert result.ok is False
    assert result.warn is False
    assert _CAVEAT in result.detail


def test_an_unrecognized_backend_fails() -> None:
    result = _result_for("nope")
    assert result.ok is False
    assert "unrecognized backend 'nope'" in result.detail


def test_detail_is_deterministic_across_runs() -> None:
    first = _result_for(CODEX_BACKEND).detail
    second = _result_for(CODEX_BACKEND).detail
    assert first == second
    # #4253: the row carries no sandbox segment.
    assert "sandbox" not in first


@pytest.mark.parametrize("backend", [CLAUDE_NATIVE_BACKEND, CODEX_BACKEND])
def test_detail_claims_no_tool_narrowing(backend: str) -> None:
    """#4594: only the tracker courier's launch narrows tools, not a stage's."""
    assert "narrowing per_" not in _result_for(backend).detail


def test_mixed_lane_yields_one_result_per_backend_in_first_appearance_order() -> None:
    lane = make_lane(
        "default",
        executors={Stage.REVIEW: CODEX_BACKEND, Stage.IMPL: OPENCODE_BACKEND},
        stages=[Stage.REVIEW, Stage.IMPL],
    )
    client = make_client(lane, name="client-a")
    results = _check_harness_capabilities({"client-a": client})
    assert [r.name for r in results] == [
        "harness-capabilities/client-a/default/codex",
        "harness-capabilities/client-a/default/opencode",
    ]


def test_mismatch_note_names_the_routed_stage_and_fails() -> None:
    lane = make_lane(
        "default", executors={Stage.FINALIZE: OPENCODE_BACKEND}, stages=[Stage.FINALIZE]
    )
    client = make_client(lane, name="client-a")
    (result,) = _check_harness_capabilities({"client-a": client})
    assert "declared, not enforced" not in result.detail
    assert "parks such a spawn as stage_unsupported" in result.detail
    assert "routes finalize to opencode" in result.detail
    assert result.ok is False
    assert result.warn is False


def test_registration_in_client_config_checks() -> None:
    client = make_client(lane_on(CODEX_BACKEND), name="client-a")
    names = {r.name for r in _client_config_checks({"client-a": client})}
    assert "harness-capabilities/client-a/default/codex" in names


def test_reexported_from_cw_doctor() -> None:
    assert doctor_pkg._check_harness_capabilities is _check_harness_capabilities
    assert "_check_harness_capabilities" in doctor_pkg.__all__


def test_default_doctor_status_is_clean_with_these_results_alone() -> None:
    client = make_client(lane_on(CODEX_BACKEND), name="client-a")
    report = DoctorReport(
        version="test", checks=_check_harness_capabilities({"client-a": client})
    )
    assert report.clean is True


def test_module_imports_only_shared_from_doctor_package() -> None:
    source = Path(inspect.getfile(cap_mod)).read_text(encoding="utf-8")
    doctor_imports = {
        node.module
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom)
        and node.module
        and node.module.startswith("cw.doctor")
    }
    assert doctor_imports == {"cw.doctor._shared"}


# RFC 0022 P2 (#4105): the profile clause. Declaration only; never severity.
_APPLIED = "profile applied"
_PARTLY = "profile partly applied (not narrowed: skills)"
_UNSUPPORTED = "profile not supported"
_ABILITY = "declared ability to narrow, not a record of what the spawn narrows"

_PROFILE_STAGE: dict[str, Stage] = {
    CLAUDE_NATIVE_BACKEND: Stage.PLAN,
    CODEX_BACKEND: Stage.PLAN,
    OPENCODE_BACKEND: Stage.PLAN,
}


def _profiled(
    backend: str,
    profile: WorkerProfile | None,
    lane_name: str = "default",
    bindings: Bindings | None = None,
) -> CheckResult:
    """One routed stage on *backend*, with *profile* on the client (or none).

    The client binds tickets to ``gh`` by default, so a narrowable row's
    profile resolves its tickets route (#4106).
    """
    stage = _PROFILE_STAGE[backend]
    lane = make_lane(lane_name, executors={stage: backend}, stages=[stage])
    client = make_client(
        lane,
        name="client-a",
        profile=profile,
        bindings=bindings if bindings is not None else bindings_github_cli(),
    )
    (result,) = _check_harness_capabilities({"client-a": client})
    return result


@pytest.mark.parametrize("backend", list(_PROFILE_STAGE))
def test_no_profile_detail_has_no_profile_clause(backend: str) -> None:
    plain = _profiled(backend, None)
    profiled = _profiled(backend, WorkerProfile())
    assert "profile " not in plain.detail
    assert profiled.detail.startswith(plain.detail)


@pytest.mark.parametrize(
    ("backend", "suffix"),
    [
        (CLAUDE_NATIVE_BACKEND, f"; {_APPLIED}; {_ABILITY}"),
        (CODEX_BACKEND, f"; {_UNSUPPORTED}; {_ABILITY}"),
        (OPENCODE_BACKEND, f"; {_UNSUPPORTED}; {_ABILITY}"),
    ],
)
def test_profile_tokens_per_backend(backend: str, suffix: str) -> None:
    result = _profiled(backend, WorkerProfile())
    assert result.detail.endswith(suffix)
    assert result.ok is True
    assert result.warn is False


def test_extras_not_honoured_on_codex_in_configured_order() -> None:
    profile = WorkerProfile(extra_mcp_servers=["c", "b"], extra_plugins=["x@m"])
    result = _profiled(CODEX_BACKEND, profile)
    assert "; extras c, b, x@m not honoured on codex (ceiling)" in result.detail
    assert _UNSUPPORTED in result.detail
    assert result.ok is True


@pytest.mark.parametrize(
    ("backend", "named"),
    [
        (OPENCODE_BACKEND, "opencode"),
    ],
)
def test_extras_on_opencode_is_named(backend: str, named: str) -> None:
    result = _profiled(backend, WorkerProfile(extra_mcp_servers=["c"]))
    assert f"; extras c not honoured on {named} (ceiling)" in result.detail


def test_extras_are_honoured_on_claude_native() -> None:
    profile = WorkerProfile(extra_mcp_servers=["c"], extra_plugins=["x@m"])
    result = _profiled(CLAUDE_NATIVE_BACKEND, profile)
    assert _APPLIED in result.detail
    assert "not honoured" not in result.detail


def test_no_extras_names_nothing() -> None:
    result = _profiled(CODEX_BACKEND, WorkerProfile())
    assert "not honoured" not in result.detail


def test_lane_block_replaces_client_block_wholesale() -> None:
    client_profile = WorkerProfile(extra_mcp_servers=["c"])
    lane = make_lane(
        "default", executors={Stage.PLAN: CODEX_BACKEND}, stages=[Stage.PLAN]
    ).model_copy(update={"worker_profile": WorkerProfile()})
    client = make_client(lane, name="client-a", profile=client_profile)
    (result,) = _check_harness_capabilities({"client-a": client})
    assert "not honoured" not in result.detail


def test_lane_without_block_falls_back_to_client_block() -> None:
    client_profile = WorkerProfile(extra_mcp_servers=["c"])
    lane = make_lane(
        "default", executors={Stage.PLAN: CODEX_BACKEND}, stages=[Stage.PLAN]
    )
    client = make_client(lane, name="client-a", profile=client_profile)
    (result,) = _check_harness_capabilities({"client-a": client})
    assert "; extras c not honoured on codex (ceiling)" in result.detail


def test_lane_block_under_client_without_block_opts_the_lane_in() -> None:
    lane = make_lane(
        "default", executors={Stage.PLAN: CODEX_BACKEND}, stages=[Stage.PLAN]
    ).model_copy(update={"worker_profile": WorkerProfile(extra_plugins=["p@m"])})
    client = make_client(lane, name="client-a")
    (result,) = _check_harness_capabilities({"client-a": client})
    assert "; extras p@m not honoured on codex (ceiling)" in result.detail


def test_unrecognized_backend_skips_profile_clause() -> None:
    client = make_client(
        lane_on("nope"),
        name="client-a",
        profile=WorkerProfile(extra_mcp_servers=["c"]),
    )
    results = _check_harness_capabilities({"client-a": client})
    (result,) = [r for r in results if r.name.endswith("/nope")]
    assert result.ok is False
    assert "profile " not in result.detail


def test_mixed_lane_each_backend_row_has_its_own_clause() -> None:
    lane = make_lane(
        "default",
        executors={Stage.REVIEW: CODEX_BACKEND, Stage.IMPL: OPENCODE_BACKEND},
        stages=[Stage.REVIEW, Stage.IMPL],
    )
    client = make_client(
        lane, name="client-a", profile=WorkerProfile(extra_mcp_servers=["c"])
    )
    by_name = {r.name: r for r in _check_harness_capabilities({"client-a": client})}
    codex_row = by_name["harness-capabilities/client-a/default/codex"]
    opencode_row = by_name["harness-capabilities/client-a/default/opencode"]
    assert _UNSUPPORTED in codex_row.detail
    assert "not honoured on codex (ceiling)" in codex_row.detail
    assert _UNSUPPORTED in opencode_row.detail
    assert "not honoured on opencode (ceiling)" in opencode_row.detail


@pytest.mark.parametrize(
    ("mcp", "skill", "level"),
    [
        (ContextNarrowing.NARROWABLE, ContextNarrowing.NARROWABLE, "profile applied"),
        (ContextNarrowing.INHERENT, ContextNarrowing.INHERENT, "profile applied"),
        (ContextNarrowing.NARROWABLE, ContextNarrowing.INHERENT, "profile applied"),
        (
            ContextNarrowing.INHERENT,
            ContextNarrowing.NONE,
            "profile partly applied (not narrowed: skills)",
        ),
        (
            ContextNarrowing.NONE,
            ContextNarrowing.INHERENT,
            "profile partly applied (not narrowed: mcp servers)",
        ),
        (ContextNarrowing.NONE, ContextNarrowing.NONE, "profile not supported"),
    ],
)
def test_profile_clause_mapping_table(
    mcp: ContextNarrowing, skill: ContextNarrowing, level: str
) -> None:
    caps = synthetic_capabilities(
        mcp_context_narrowing=mcp, skill_context_narrowing=skill
    )
    client = make_client(
        lane_on(CODEX_BACKEND),
        name="client-a",
        profile=WorkerProfile(),
        bindings=bindings_github_cli(),
    )
    clause = cap_mod._profile_clause(client, "default", CODEX_BACKEND, caps)
    assert clause == f"; {level}; {_ABILITY}"


_BAD_JSON = "{not json"


def _profiled_at(backend: str, workspace: Path) -> CheckResult:
    """As :func:`_profiled`, with the client checkout rooted at *workspace*."""
    stage = _PROFILE_STAGE[backend]
    lane = make_lane("default", executors={stage: backend}, stages=[stage])
    client = make_client(
        lane,
        name="client-a",
        profile=WorkerProfile(),
        workspace_path=workspace,
        bindings=bindings_github_cli(),
    )
    (result,) = _check_harness_capabilities({"client-a": client})
    return result


def test_unreadable_user_settings_replaces_profile_applied(tmp_path: Path) -> None:
    user_settings = Path.home() / ".claude" / "settings.json"
    user_settings.parent.mkdir(parents=True, exist_ok=True)
    user_settings.write_text(_BAD_JSON, encoding="utf-8")

    result = _profiled_at(CLAUDE_NATIVE_BACKEND, tmp_path)

    assert f"; {_PARTLY}; settings read failed: {user_settings}: malformed JSON" in (
        result.detail
    )
    assert _APPLIED not in result.detail


def test_broken_checkout_settings_is_named(tmp_path: Path) -> None:
    checkout_settings = tmp_path / ".claude" / "settings.json"
    checkout_settings.parent.mkdir(parents=True, exist_ok=True)
    checkout_settings.write_text(_BAD_JSON, encoding="utf-8")

    result = _profiled_at(CLAUDE_NATIVE_BACKEND, tmp_path)

    assert f"settings read failed: {checkout_settings}: malformed JSON" in result.detail


def test_read_failure_keeps_ok_and_warn(tmp_path: Path) -> None:
    user_settings = Path.home() / ".claude" / "settings.json"
    user_settings.parent.mkdir(parents=True, exist_ok=True)
    user_settings.write_text(_BAD_JSON, encoding="utf-8")

    result = _profiled_at(CLAUDE_NATIVE_BACKEND, tmp_path)

    assert result.ok is True
    assert result.warn is False


def test_codex_row_ignores_a_read_failure(tmp_path: Path) -> None:
    user_settings = Path.home() / ".claude" / "settings.json"
    user_settings.parent.mkdir(parents=True, exist_ok=True)
    user_settings.write_text(_BAD_JSON, encoding="utf-8")

    result = _profiled_at(CODEX_BACKEND, tmp_path)

    assert "settings read failed" not in result.detail


def test_profile_detail_is_deterministic() -> None:
    profile = WorkerProfile(extra_mcp_servers=["c", "b"])
    assert (
        _profiled(CODEX_BACKEND, profile).detail
        == _profiled(CODEX_BACKEND, profile).detail
    )


# RFC 0022 P3 (#4106): the narrowable row carries the spawn's report.
_NO_DEF = "no definition in local, project or user scope"
_CHECKED = "checked from the main checkout"


def test_profile_clause_names_omitted_entries() -> None:
    result = _profiled(CLAUDE_NATIVE_BACKEND, WorkerProfile(extra_mcp_servers=["c"]))
    assert result.detail.endswith(
        f"; {_APPLIED}; omitted unresolved: c ({_NO_DEF}); {_CHECKED}; {_ABILITY}"
    )
    assert result.ok is True
    assert result.warn is False


def test_profile_clause_says_not_applied_for_tickets() -> None:
    tickets = bindings_linear_mcp(harnesses=("claude-native",))
    result = _profiled(CLAUDE_NATIVE_BACKEND, WorkerProfile(), bindings=tickets)
    assert result.detail.endswith(
        f"; profile not applied: tickets unresolved; unresolved: linear ({_NO_DEF});"
        f" {_CHECKED}; {_ABILITY}"
    )
    assert _APPLIED not in result.detail
    assert result.ok is True
    assert result.warn is False


def test_profile_clause_without_unresolved_names_is_unchanged() -> None:
    result = _profiled(CLAUDE_NATIVE_BACKEND, WorkerProfile())
    assert result.detail.endswith(f"; {_APPLIED}; {_ABILITY}")
    assert _CHECKED not in result.detail


def test_profile_clause_writes_no_file() -> None:
    _profiled(CLAUDE_NATIVE_BACKEND, WorkerProfile(extra_mcp_servers=["c"]))
    assert not (cw.config.state_dir() / "worker-profile").exists()


def test_non_narrowable_rows_read_no_claude_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _refuse(*_args: object, **_kwargs: object) -> None:
        msg = "non-narrowable rows must not evaluate the profile"
        raise AssertionError(msg)

    monkeypatch.setattr(cap_mod, "evaluate_worker_profile", _refuse)
    for backend in (CODEX_BACKEND, OPENCODE_BACKEND):
        detail = _profiled(backend, WorkerProfile(extra_mcp_servers=["c"])).detail
        assert _CHECKED not in detail
        assert detail.endswith(_ABILITY)


def test_profile_evaluation_error_is_reported_and_logged_at_debug(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    boom = PermissionError(errno.EACCES, "detail")

    def _raise(*_args: object, **_kwargs: object) -> None:
        raise boom

    monkeypatch.setattr(launch, "select_claude_mcp_servers", _raise)
    caplog.set_level(logging.DEBUG, logger="cw.doctor.capabilities")
    result = _profiled(CLAUDE_NATIVE_BACKEND, WorkerProfile())
    assert result.detail.endswith(
        "; profile not applied: could not read profile sources (detail)"
        f"; {_CHECKED}; {_ABILITY}"
    )
    records = [r for r in caplog.records if r.name == "cw.doctor.capabilities"]
    assert [r.levelno for r in records] == [logging.DEBUG]
    assert records[0].exc_info is not None
    assert records[0].exc_info[1] is boom
