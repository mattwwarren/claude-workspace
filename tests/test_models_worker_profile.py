"""Tests for ``cw.models.worker_profile`` and the ``worker_profile`` blocks (#4104).

RFC 0022 P1: the opt-in ``worker_profile`` block on ``ClientConfig`` and
``LaneConfig``, its structure-only validation, and how it loads through
``clients.yaml``. The resolver lives in ``tests/test_worker_profile.py``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
import yaml
from click.testing import CliRunner
from cw.models.worker_profile import WorkerProfile
from pydantic import ValidationError

import cw.backend_mcp_config
import cw.config
from cw.cli import main
from cw.config import load_clients
from cw.exceptions import ConfigValidationError
from cw.models import ClientConfig, LaneConfig
from tests.test_models_bindings import _client

if TYPE_CHECKING:
    from pathlib import Path

_FIELDS = ("extra_mcp_servers", "extra_plugins")


def _write_clients(text: str) -> None:
    path = cw.config.clients_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _acme_yaml(workspace: Path, body: str = "") -> str:
    workspace.mkdir(parents=True, exist_ok=True)
    return f"clients:\n  acme:\n    workspace_path: {workspace}\n{body}"


class TestWorkerProfileModel:
    def test_fields_are_exactly_the_two_extras(self) -> None:
        assert set(WorkerProfile.model_fields) == set(_FIELDS)
        assert WorkerProfile.model_config["extra"] == "forbid"

    def test_defaults_are_independent_empty_lists(self) -> None:
        first, second = WorkerProfile(), WorkerProfile()
        first.extra_mcp_servers.append("x")
        assert second.extra_mcp_servers == []
        assert second.extra_plugins == []

    def test_unknown_key_is_rejected_naming_it(self) -> None:
        with pytest.raises(ValidationError) as excinfo:
            WorkerProfile.model_validate({"extra_mcp_server": ["x"]})
        errors = excinfo.value.errors()
        assert [e["type"] for e in errors] == ["extra_forbidden"]
        assert errors[0]["loc"] == ("extra_mcp_server",)

    @pytest.mark.parametrize("field", _FIELDS)
    @pytest.mark.parametrize("blank", ["", "   "])
    def test_blank_entry_is_rejected_naming_field_and_entry(
        self, field: str, blank: str
    ) -> None:
        with pytest.raises(ValidationError, match=f"{field} entry {blank!r} is blank"):
            WorkerProfile.model_validate({field: ["ok", blank]})

    @pytest.mark.parametrize("field", _FIELDS)
    @pytest.mark.parametrize(
        "entries",
        [["linear", "linear"], ["linear", " linear "]],
        ids=["exact", "strip"],
    )
    def test_duplicate_entry_is_rejected_naming_field_and_entry(
        self, field: str, entries: list[str]
    ) -> None:
        with pytest.raises(
            ValidationError, match=f"{field} entry 'linear' is duplicated"
        ):
            WorkerProfile.model_validate({field: entries})

    @pytest.mark.parametrize("field", _FIELDS)
    def test_entries_are_stripped_and_order_preserved(self, field: str) -> None:
        profile = WorkerProfile.model_validate({field: [" b ", "a"]})
        assert getattr(profile, field) == ["b", "a"]

    @pytest.mark.parametrize("field", _FIELDS)
    @pytest.mark.parametrize("value", [[1], None, "linear"])
    def test_non_string_entry_and_null_list_are_rejected(
        self, field: str, value: object
    ) -> None:
        with pytest.raises(ValidationError):
            WorkerProfile.model_validate({field: value})

    def test_dump_round_trips_and_is_json_safe(self) -> None:
        profile = WorkerProfile(extra_mcp_servers=["a"], extra_plugins=["p@m"])
        dumped = json.loads(json.dumps(profile.model_dump()))
        assert WorkerProfile.model_validate(dumped) == profile
        empty = json.loads(json.dumps(WorkerProfile().model_dump()))
        assert WorkerProfile.model_validate(empty) == WorkerProfile()


class TestConfigSurface:
    def test_client_and_lane_default_to_no_profile(self) -> None:
        assert _client().worker_profile is None
        assert LaneConfig(name="x").worker_profile is None

    def test_empty_block_opts_in(self) -> None:
        profile = _client(worker_profile={}).worker_profile
        assert profile is not None
        assert profile == WorkerProfile()
        lane = LaneConfig.model_validate({"name": "x", "worker_profile": {}})
        assert lane.worker_profile == WorkerProfile()

    def test_null_block_is_no_profile(self) -> None:
        assert _client(worker_profile=None).worker_profile is None
        lane = LaneConfig.model_validate({"name": "x", "worker_profile": None})
        assert lane.worker_profile is None

    @pytest.mark.parametrize("value", ["linear", ["linear"]])
    def test_non_mapping_block_is_rejected_naming_the_field(
        self, value: object
    ) -> None:
        with pytest.raises(ValidationError) as excinfo:
            _client(worker_profile=value)
        assert all("worker_profile" in e["loc"] for e in excinfo.value.errors()), (
            excinfo.value.errors()
        )

    def test_lane_block_error_names_lane_path(self) -> None:
        with pytest.raises(ValidationError) as excinfo:
            _client(lanes=[{"name": "fast", "worker_profile": {"bogus": 1}}])
        locs = [e["loc"] for e in excinfo.value.errors()]
        assert locs == [("lanes", 0, "worker_profile", "bogus")]

    def test_lane_block_under_profile_less_client_validates(self) -> None:
        """R15: no cross-field load validator; the lane block stands alone."""
        client = _client(
            lanes=[{"name": "fast", "worker_profile": {"extra_mcp_servers": ["x"]}}]
        )
        assert client.worker_profile is None
        assert client.lanes[0].worker_profile == WorkerProfile(extra_mcp_servers=["x"])


_PRE_CHANGE_BODY = """\
    worker_model: claude-sonnet-4-6
    worker_effort: high
    review:
      convergence: clean
      max_cycles: 3
    bindings:
      tickets:
        system: github-issues
        cli: gh
      code_host:
        system: github
        cli: gh
    lanes:
    - name: fast
      max_parallel: 3
      priority: 5
      pipeline:
        stages: [plan, impl, review, finalize]
        executors:
          review:
            backend: codex
    - name: slow
"""


class TestLoadClients:
    def test_pre_change_yaml_loads_unchanged(self, tmp_path: Path) -> None:
        text = _acme_yaml(tmp_path / "ws", _PRE_CHANGE_BODY)
        _write_clients(text)
        raw_lanes = yaml.safe_load(text)["clients"]["acme"]["lanes"]

        client = load_clients()["acme"]

        assert client.worker_profile is None
        assert [ln.name for ln in client.lanes] == ["fast", "slow"]
        for loaded, raw in zip(client.lanes, raw_lanes, strict=True):
            assert loaded.worker_profile is None
            got = loaded.model_dump(mode="json")
            want = LaneConfig.model_validate(raw).model_dump(mode="json")
            got.pop("worker_profile")
            want.pop("worker_profile")
            assert got == want
        fast, slow = client.lanes
        assert fast.max_parallel == 3
        assert fast.priority == 5
        assert fast.pipeline is not None
        assert [s.value for s in fast.pipeline.stages] == [
            "plan",
            "impl",
            "review",
            "finalize",
        ]
        assert fast.pipeline.executors[next(iter(fast.pipeline.executors))].backend == (
            "codex"
        )
        assert slow.pipeline is None
        assert client.worker_model == "claude-sonnet-4-6"
        assert client.worker_effort is not None
        assert client.worker_effort.value == "high"
        assert client.review.convergence == "clean"
        assert client.review.max_cycles == 3
        assert client.bindings.tickets is not None

    def test_profile_loads_at_client_and_lane(self, tmp_path: Path) -> None:
        body = (
            "    worker_profile:\n"
            "      extra_mcp_servers: [notion]\n"
            "    lanes:\n"
            "    - name: fast\n"
            "      worker_profile: {}\n"
            "    - name: slow\n"
        )
        _write_clients(_acme_yaml(tmp_path / "ws", body))
        client = load_clients()["acme"]
        assert client.worker_profile == WorkerProfile(extra_mcp_servers=["notion"])
        assert client.lanes[0].worker_profile == WorkerProfile()
        assert client.lanes[1].worker_profile is None

    def test_lane_only_block_loads_under_profile_less_client(
        self, tmp_path: Path
    ) -> None:
        body = (
            "    lanes:\n"
            "    - name: fast\n"
            "      worker_profile:\n"
            "        extra_plugins: [p@m]\n"
            "    - name: slow\n"
        )
        _write_clients(_acme_yaml(tmp_path / "ws", body))
        client = load_clients()["acme"]
        assert client.worker_profile is None
        assert client.lanes[0].worker_profile == WorkerProfile(extra_plugins=["p@m"])
        assert client.lanes[1].worker_profile is None

    @pytest.mark.parametrize(
        ("body", "loc"),
        [
            ("    worker_profile:\n      bogus_key: 1\n", "worker_profile.bogus_key"),
            (
                "    lanes:\n    - name: fast\n      worker_profile:\n"
                "        bogus_key: 1\n",
                "lanes.0.worker_profile.bogus_key",
            ),
        ],
        ids=["client", "lane"],
    )
    def test_unknown_key_fails_load_naming_key_and_client(
        self, tmp_path: Path, body: str, loc: str
    ) -> None:
        _write_clients(_acme_yaml(tmp_path / "ws", body))
        with pytest.raises(ConfigValidationError) as excinfo:
            load_clients()
        message = str(excinfo.value)
        assert "invalid config for client 'acme'" in message
        assert loc in message
        assert "Extra inputs are not permitted" in message

    @pytest.mark.parametrize(
        ("entries", "needle"),
        [
            ('["  "]', "extra_plugins entry '  ' is blank"),
            ("[a, ' a']", "extra_plugins entry 'a' is duplicated"),
        ],
        ids=["blank", "duplicate"],
    )
    def test_blank_and_duplicate_extras_fail_load(
        self, tmp_path: Path, entries: str, needle: str
    ) -> None:
        body = f"    worker_profile:\n      extra_plugins: {entries}\n"
        _write_clients(_acme_yaml(tmp_path / "ws", body))
        with pytest.raises(ConfigValidationError) as excinfo:
            load_clients()
        message = str(excinfo.value)
        assert "invalid config for client 'acme'" in message
        assert "worker_profile.extra_plugins" in message
        assert needle in message

    def test_load_does_not_read_declared_servers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R1: load checks structure only; no declared-server read."""

        def _boom(*_args: object, **_kwargs: object) -> object:
            msg = "config load must not read backend MCP config"
            raise AssertionError(msg)

        for name in ("scan_declared_servers", "read_backend_mcp", "user_layer_path"):
            monkeypatch.setattr(cw.backend_mcp_config, name, _boom)
        body = "    worker_profile:\n      extra_mcp_servers: [never-declared]\n"
        _write_clients(_acme_yaml(tmp_path / "ws", body))
        client = load_clients()["acme"]
        assert client.worker_profile == WorkerProfile(
            extra_mcp_servers=["never-declared"]
        )


class TestLaneCli:
    def test_lane_ls_json_carries_worker_profile(self, tmp_path: Path) -> None:
        """``cw lane ls --json`` dumps each lane's ``worker_profile``.

        ``cw lane ls`` iterates ``client.effective_lanes``, which synthesizes
        ``LaneConfig(name=DEFAULT_LANE)`` when no lanes are declared; a
        synthetic lane has no block and falls back to the client block (R14).
        """
        body = (
            "    lanes:\n"
            "    - name: fast\n"
            "      worker_profile:\n"
            "        extra_mcp_servers: [notion]\n"
            "    - name: slow\n"
        )
        _write_clients(_acme_yaml(tmp_path / "ws", body))

        result = CliRunner().invoke(main, ["lane", "ls", "acme", "--json"])

        assert result.exit_code == 0, result.output
        by_name = {item["name"]: item for item in json.loads(result.output)}
        assert by_name["fast"]["worker_profile"] == {
            "extra_mcp_servers": ["notion"],
            "extra_plugins": [],
        }
        assert by_name["slow"]["worker_profile"] is None

    def test_synthetic_default_lane_lists_no_block(self, tmp_path: Path) -> None:
        body = "    worker_profile:\n      extra_mcp_servers: [notion]\n"
        _write_clients(_acme_yaml(tmp_path / "ws", body))

        result = CliRunner().invoke(main, ["lane", "ls", "acme", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert [item["name"] for item in data] == ["default"]
        assert data[0]["worker_profile"] is None
        assert ClientConfig.model_fields["worker_profile"].default is None
