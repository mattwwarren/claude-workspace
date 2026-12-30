"""Tests for ``cw.doctor.codex_capability`` (#1238, #4566).

The probe is patched at ``cw.doctor.codex_capability.codex_capability_diagnosis``;
its subprocess/parse mechanics are covered in ``test_codex_executor.py``. A
missing binary fails only when a configured lane routes to Codex (#4566).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw.config import clients_file
from cw.doctor import CheckResult, _check_codex_capability, run_doctor
from cw.executor import (
    CODEX_NOT_FOUND,
    CODEX_VERSION_PROBE_TIMEOUT,
    CODEX_VERSION_UNKNOWN,
    CodexCapabilityDiagnosis,
)
from cw.models import CLAUDE_NATIVE_BACKEND, CODEX_BACKEND, OPENCODE_BACKEND, Stage
from cw.models.client import ReviewConfig
from tests._clients_yaml import write_clients_yaml
from tests._doctor_helpers import PIPELINE_STAGES, make_client, make_lane

if TYPE_CHECKING:
    from pathlib import Path

    from cw.doctor import DoctorReport
    from cw.models import ClientConfig

_INSTALL_HINT = "npm install -g @openai/codex"
_NOT_REQUIRED = (
    "codex binary not found; not required: no configured lane routes to Codex"
)


def _stub_probe(
    monkeypatch: pytest.MonkeyPatch, diagnosis: str | None, detail: str
) -> None:
    monkeypatch.setattr(
        "cw.doctor.codex_capability.codex_capability_diagnosis",
        lambda: CodexCapabilityDiagnosis(diagnosis, detail),
    )


@pytest.fixture
def codex_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_probe(monkeypatch, CODEX_NOT_FOUND, "codex binary not found")


def _clean(confirm: str | None = None) -> ReviewConfig:
    return ReviewConfig.model_validate(
        {"convergence": "clean", "confirm_backend": confirm}
    )


def _check(*clients: ClientConfig) -> CheckResult:
    return _check_codex_capability({client.name: client for client in clients})


def _assert_not_required(result: CheckResult) -> None:
    assert result.name == "codex-capability"
    assert result.ok is True
    assert result.warn is False
    assert result.detail == _NOT_REQUIRED


def _assert_required_by(result: CheckResult, route: str) -> None:
    assert result.name == "codex-capability"
    assert result.ok is False
    assert route in result.detail
    assert _INSTALL_HINT in result.detail


#: One client with no codex route and one with a codex REVIEW lane.
_UNROUTED = make_client(backend=CLAUDE_NATIVE_BACKEND)
_ROUTED = make_client(backend=CODEX_BACKEND)
_BOTH_ROUTINGS = pytest.mark.parametrize(
    "client", [_UNROUTED, _ROUTED], ids=["unrouted", "routed"]
)


class TestPresentBinary:
    """An installed codex reads the same whether or not a lane routes to it."""

    @_BOTH_ROUTINGS
    def test_version_unknown_warns(
        self, monkeypatch: pytest.MonkeyPatch, client: ClientConfig
    ) -> None:
        _stub_probe(
            monkeypatch, CODEX_VERSION_UNKNOWN, "could not parse version: garbage"
        )
        result = _check(client)
        assert result.ok is True
        assert result.warn is True
        assert "garbage" in result.detail

    @_BOTH_ROUTINGS
    def test_probe_timeout_warns_with_hint(
        self, monkeypatch: pytest.MonkeyPatch, client: ClientConfig
    ) -> None:
        _stub_probe(
            monkeypatch, CODEX_VERSION_PROBE_TIMEOUT, "codex --version timed out (10s)"
        )
        result = _check(client)
        assert result.ok is True
        assert result.warn is True
        assert "timed out (10s)" in result.detail
        assert "`cw dev-queue requeue`" in result.detail
        assert CODEX_VERSION_PROBE_TIMEOUT in result.detail

    @_BOTH_ROUTINGS
    def test_capable_ok_no_warn(
        self, monkeypatch: pytest.MonkeyPatch, client: ClientConfig
    ) -> None:
        _stub_probe(monkeypatch, None, "0.144.5")
        result = _check(client)
        assert result.ok is True
        assert result.warn is False
        assert result.detail == "0.144.5"


@pytest.mark.usefixtures("codex_absent")
class TestAbsentBinaryStageRoutes:
    """Which stage executor routes make a missing binary a failure."""

    def test_no_clients_is_not_required(self) -> None:
        _assert_not_required(_check_codex_capability({}))

    def test_all_claude_client_is_not_required(self) -> None:
        _assert_not_required(_check(_UNROUTED))

    @pytest.mark.parametrize("stage", PIPELINE_STAGES)
    def test_each_codex_stage_fails_naming_lane_and_stage(self, stage: Stage) -> None:
        lane = make_lane("fast", executors={stage: CODEX_BACKEND})
        if stage is Stage.REVIEW:
            lane = make_lane("fast", backend=CODEX_BACKEND)
        client = make_client(lane, backend=CLAUDE_NATIVE_BACKEND)
        _assert_required_by(_check(client), f"client-a/fast ({stage.value})")

    def test_client_level_codex_stage_fails_on_the_default_lane(self) -> None:
        _assert_required_by(_check(_ROUTED), "client-a/default (review)")

    def test_names_every_route_and_no_unrouted_lane(self) -> None:
        mixed = make_client(
            make_lane("codex-lane", backend=CODEX_BACKEND),
            make_lane("claude-lane"),
            backend=CLAUDE_NATIVE_BACKEND,
        )
        other = make_client(
            name="client-b",
            backend=CODEX_BACKEND,
            executors={Stage.IMPL: CODEX_BACKEND},
        )
        result = _check(mixed, other)
        _assert_required_by(
            result, "client-a/codex-lane (review), client-b/default (impl, review)"
        )
        assert "claude-lane" not in result.detail

    def test_every_lane_overriding_codex_to_claude_is_not_required(self) -> None:
        client = make_client(
            make_lane("one", backend=CLAUDE_NATIVE_BACKEND),
            make_lane("two", backend=CLAUDE_NATIVE_BACKEND),
            backend=CODEX_BACKEND,
        )
        _assert_not_required(_check(client))

    def test_codex_executor_on_an_omitted_stage_is_not_required(self) -> None:
        client = make_client(
            make_lane("no-review", stages=[Stage.PLAN, Stage.IMPL]),
            backend=CODEX_BACKEND,
        )
        _assert_not_required(_check(client))


@pytest.mark.usefixtures("codex_absent")
class TestAbsentBinaryConfirmRound:
    """The clean-mode confirm round counts when it resolves to codex."""

    @pytest.mark.parametrize(
        ("backend", "confirm"),
        [
            (CLAUDE_NATIVE_BACKEND, None),
            (CLAUDE_NATIVE_BACKEND, "codex"),
            (OPENCODE_BACKEND, "codex"),
        ],
    )
    def test_codex_confirm_fails(self, backend: str, confirm: str | None) -> None:
        client = make_client(backend=backend, review=_clean(confirm))
        _assert_required_by(_check(client), "client-a/default (review confirm)")

    @pytest.mark.parametrize(
        ("backend", "confirm"),
        [
            (CLAUDE_NATIVE_BACKEND, "claude"),
            (CLAUDE_NATIVE_BACKEND, "none"),
            (OPENCODE_BACKEND, None),
            ("bogus", None),
            ("bogus", "codex"),
        ],
    )
    def test_no_codex_confirm_is_not_required(
        self, backend: str, confirm: str | None
    ) -> None:
        client = make_client(backend=backend, review=_clean(confirm))
        _assert_not_required(_check(client))

    def test_clean_lane_without_review_is_not_required(self) -> None:
        client = make_client(
            make_lane("no-review", stages=[Stage.PLAN, Stage.IMPL]),
            backend=CLAUDE_NATIVE_BACKEND,
            review=_clean(),
        )
        _assert_not_required(_check(client))

    def test_blocking_mode_ignores_the_confirm_backend(self) -> None:
        client = make_client(
            backend=CLAUDE_NATIVE_BACKEND,
            review=ReviewConfig(confirm_backend="codex"),
        )
        _assert_not_required(_check(client))


class TestRunDoctor:
    """The real check, wired into the report with the loaded clients.

    The autouse guard hides the host's codex, so the real probe reports it
    absent.
    """

    @pytest.fixture(autouse=True)
    def _claude_ok(self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path) -> None:
        monkeypatch.setattr(
            "cw.doctor.core._check_claude_version",
            lambda: CheckResult("claude-version", ok=True, detail="stubbed"),
        )

    @staticmethod
    def _codex_line(report: DoctorReport) -> CheckResult:
        (check,) = [c for c in report.checks if c.name == "codex-capability"]
        return check

    def test_reports_the_probe_version_line(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _stub_probe(monkeypatch, None, "0.144.5")
        check = self._codex_line(run_doctor())
        assert check.ok is True
        assert check.detail == "0.144.5"

    def test_no_clients_yaml_is_not_required(self) -> None:
        _assert_not_required(self._codex_line(run_doctor()))

    def test_codex_client_in_clients_yaml_fails(self, tmp_path: Path) -> None:
        client = make_client(backend=CODEX_BACKEND, workspace_path=tmp_path)
        write_clients_yaml(client)
        _assert_required_by(self._codex_line(run_doctor()), "client-a/default (review)")

    def test_broken_clients_yaml_fails_only_its_own_line(self) -> None:
        path = clients_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("clients: [unclosed\n  - : :\n", encoding="utf-8")
        report = run_doctor()
        _assert_not_required(self._codex_line(report))
        (clients_check,) = [c for c in report.checks if c.name == "clients.yaml"]
        assert clients_check.ok is False
        assert report.ok is False
