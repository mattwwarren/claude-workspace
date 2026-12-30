"""Tests for cw.doctor._shared: ``ReapScope`` and the orchestrator config loader.

``ReapScope`` (#2716) is the frozen ``(client, ticket)`` value a scoped
``cw doctor --reap --ticket <T> -c <C>`` carries into the reap. The settings
reader moved to ``cw.claude_settings`` (tests in ``test_claude_settings.py``).
"""

from __future__ import annotations

import dataclasses

import pytest
import yaml
from pydantic import ValidationError

from cw.doctor import ReapScope as ReexportedReapScope
from cw.doctor._shared import ReapScope, orchestrator_config_or_default
from cw.exceptions import ConfigValidationError, CwError
from cw.models import OrchestratorConfig


class TestReapScope:
    """The frozen ``(client, ticket)`` value of a scoped reap (#2716)."""

    def test_is_frozen(self) -> None:
        scope = ReapScope("acme", "ACM-1")
        field_name = "client"

        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(scope, field_name, "other")

    def test_key_is_client_then_ticket(self) -> None:
        assert ReapScope("acme", "ACM-1").key == ("acme", "ACM-1")

    def test_covers_only_the_exact_pair(self) -> None:
        scope = ReapScope("acme", "ACM-1")

        assert scope.covers("acme", "ACM-1") is True
        assert scope.covers("other", "ACM-1") is False
        assert scope.covers("acme", "ACM-2") is False
        assert scope.covers("acme", None) is False

    def test_is_reexported_from_the_package(self) -> None:
        assert ReexportedReapScope is ReapScope


class TestOrchestratorConfigOrDefault:
    """The one degrade-to-defaults loader every doctor check shares (#3162)."""

    def test_returns_the_loaded_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cfg = OrchestratorConfig(inbox_line_count_warn=7)
        monkeypatch.setattr("cw.doctor._shared.load_orchestrator_config", lambda: cfg)

        assert orchestrator_config_or_default() is cfg

    @pytest.mark.parametrize(
        "error",
        [
            OSError("unreadable"),
            yaml.YAMLError("bad yaml"),
            CwError("cw failure"),
            ConfigValidationError("bad config"),
            ValidationError.from_exception_data("OrchestratorConfig", []),
        ],
        ids=["oserror", "yaml", "cwerror", "config-validation", "pydantic"],
    )
    def test_degrades_to_defaults_on_load_failure(
        self, monkeypatch: pytest.MonkeyPatch, error: Exception
    ) -> None:
        def _raise() -> OrchestratorConfig:
            raise error

        monkeypatch.setattr("cw.doctor._shared.load_orchestrator_config", _raise)

        assert orchestrator_config_or_default() == OrchestratorConfig()
