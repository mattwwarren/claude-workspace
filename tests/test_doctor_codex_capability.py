"""Tests for ``cw.doctor.codex_capability`` (#1238)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.doctor import CheckResult, _check_codex_capability, run_doctor
from cw.executor import (
    CODEX_NOT_FOUND,
    CODEX_VERSION_PROBE_TIMEOUT,
    CODEX_VERSION_UNKNOWN,
    CodexCapabilityDiagnosis,
)

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


class TestCheckCodexCapability:
    """_check_codex_capability maps the 3-state probe onto a CheckResult.

    Monkeypatches ``codex_capability_diagnosis`` in ``cw.doctor.codex_capability``
    directly — the subprocess/parse mechanics are covered in test_codex_executor.py.
    """

    def test_not_found_fails_with_install_hint(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "cw.doctor.codex_capability.codex_capability_diagnosis",
            lambda: CodexCapabilityDiagnosis(CODEX_NOT_FOUND, "codex binary not found"),
        )
        result = _check_codex_capability()
        assert result.name == "codex-capability"
        assert result.ok is False
        assert "npm install -g @openai/codex" in result.detail

    def test_version_unknown_warns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "cw.doctor.codex_capability.codex_capability_diagnosis",
            lambda: CodexCapabilityDiagnosis(
                CODEX_VERSION_UNKNOWN, "could not parse version: garbage"
            ),
        )
        result = _check_codex_capability()
        assert result.ok is True
        assert result.warn is True
        assert "garbage" in result.detail

    def test_probe_timeout_warns_with_hint(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "cw.doctor.codex_capability.codex_capability_diagnosis",
            lambda: CodexCapabilityDiagnosis(
                CODEX_VERSION_PROBE_TIMEOUT, "codex --version timed out (10s)"
            ),
        )
        result = _check_codex_capability()
        assert result.ok is True
        assert result.warn is True
        assert "timed out (10s)" in result.detail
        assert "`cw dev-queue requeue`" in result.detail
        assert CODEX_VERSION_PROBE_TIMEOUT in result.detail

    def test_capable_ok_no_warn(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "cw.doctor.codex_capability.codex_capability_diagnosis",
            lambda: CodexCapabilityDiagnosis(None, "0.144.5"),
        )
        result = _check_codex_capability()
        assert result.ok is True
        assert result.warn is False
        assert result.detail == "0.144.5"

    def test_run_doctor_includes_codex_capability_check(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        # Stub only claude-version so the REAL _check_codex_capability is wired
        # into run_doctor; drive its probe via codex_capability_diagnosis.
        monkeypatch.setattr(
            "cw.doctor.core._check_claude_version",
            lambda: CheckResult("claude-version", ok=True, detail="stubbed"),
        )
        monkeypatch.setattr(
            "cw.doctor.codex_capability.codex_capability_diagnosis",
            lambda: CodexCapabilityDiagnosis(None, "0.144.5"),
        )
        report = run_doctor()
        codex_checks = [c for c in report.checks if c.name == "codex-capability"]
        assert len(codex_checks) == 1
        assert codex_checks[0].ok is True
        assert codex_checks[0].detail == "0.144.5"
