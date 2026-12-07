"""Tests for ``cw.worker_profile`` — the worker-profile resolver (#4104).

RFC 0022 P1: ``resolve_worker_profile(client, lane, harness)`` derives the MCP
servers, plugins and skill sources a profiled worker may load. It is a
ceiling, never a grant: no codex or opencode argv builder consumes it, which
``TestCeilingNeverGrant`` pins structurally.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest
from pydantic import ValidationError

from cw import opencode_runner
from cw.codex_finalize._argv import build_finalize_argv
from cw.codex_impl._argv import build_impl_argv
from cw.codex_plan._argv import build_plan_argv
from cw.codex_runner import build_codex_run_argv
from cw.models import LaneConfig
from cw.models.bindings import Bindings, Role
from cw.models.enums import SandboxMode
from cw.models.worker_profile import WorkerProfile
from cw.tracker_io._argv import build_tracker_io_argv
from cw.worker_profile import (
    ResolvedWorkerProfile,
    SkillSource,
    effective_worker_profile,
    resolve_worker_profile,
)
from tests._doctor_helpers import make_client
from tests._package_split_helpers import SRC_ROOT, _run_cold
from tests._shared.bindings_builders import bindings_github_cli, bindings_linear_mcp

_PLUGIN = "linear@acme-marketplace"
_HARNESSES = ("claude-native", "codex", "opencode")
_EXTRAS = WorkerProfile(extra_mcp_servers=["notion"], extra_plugins=["x@m"])


def _four_role_bindings() -> Bindings:
    def _role(system: str, server: str) -> dict[str, object]:
        return {"system": system, "mcp": {"codex": {"server": server}}}

    return Bindings.model_validate(
        {
            "chat": _role("slack", "srv-chat"),
            "code_host": _role("gitlab", "srv-code"),
            "knowledge": _role("notion", "srv-knowledge"),
            "tickets": _role("linear", "srv-tickets"),
        }
    )


class TestNoProfile:
    @pytest.mark.parametrize("harness", [*_HARNESSES, "local", "nope"])
    @pytest.mark.parametrize("lane", [None, "default", "fast", "unknown"])
    def test_no_block_anywhere_resolves_to_none(
        self, harness: str, lane: str | None
    ) -> None:
        client = make_client(
            LaneConfig(name="fast"),
            bindings=bindings_linear_mcp(plugin_id=_PLUGIN),
        )
        assert resolve_worker_profile(client, lane, harness) is None


class TestResolution:
    def test_empty_profile_with_no_bindings(self) -> None:
        client = make_client(profile=WorkerProfile())
        resolved = resolve_worker_profile(client, None, "codex")
        assert resolved is not None
        assert resolved.mcp_servers == ()
        assert resolved.plugins == ()
        assert resolved.skill_sources == (SkillSource.REPO_CLAUDE,)

    def test_linear_plugin_on_claude_native_server_on_codex(self) -> None:
        client = make_client(
            bindings=bindings_linear_mcp(
                server="linear", plugin_id=_PLUGIN, harnesses=("codex", "opencode")
            ),
            profile=_EXTRAS,
        )
        native = resolve_worker_profile(client, None, "claude-native")
        assert native == ResolvedWorkerProfile(
            mcp_servers=("notion",), plugins=(_PLUGIN, "x@m")
        )
        for harness in ("codex", "opencode"):
            resolved = resolve_worker_profile(client, None, harness)
            assert resolved == ResolvedWorkerProfile(
                mcp_servers=("linear", "notion"), plugins=("x@m",)
            )

    def test_cli_role_contributes_nothing(self) -> None:
        client = make_client(bindings=bindings_github_cli(), profile=_EXTRAS)
        for harness in _HARNESSES:
            resolved = resolve_worker_profile(client, None, harness)
            assert resolved is not None
            assert resolved.mcp_servers == ("notion",)
            assert resolved.plugins == ("x@m",)

    def test_role_enum_order(self) -> None:
        assert [role.value for role in Role] == [
            "tickets",
            "knowledge",
            "code_host",
            "chat",
        ]
        client = make_client(bindings=_four_role_bindings(), profile=WorkerProfile())
        resolved = resolve_worker_profile(client, None, "codex")
        assert resolved is not None
        assert resolved.mcp_servers == (
            "srv-tickets",
            "srv-knowledge",
            "srv-code",
            "srv-chat",
        )

    def test_dedupe_is_stable(self) -> None:
        bindings = Bindings.model_validate(
            {
                "tickets": {"system": "linear", "mcp": {"codex": {"server": "a"}}},
                "knowledge": {"system": "notion", "mcp": {"codex": {"server": "b"}}},
                "chat": {"system": "slack", "mcp": {"codex": {"server": "a"}}},
            }
        )
        client = make_client(
            bindings=bindings,
            profile=WorkerProfile(extra_mcp_servers=["c", "b"]),
        )
        resolved = resolve_worker_profile(client, None, "codex")
        assert resolved is not None
        assert resolved.mcp_servers == ("a", "b", "c")

    def test_plugin_extra_equal_to_bound_plugin_appears_once(self) -> None:
        client = make_client(
            bindings=bindings_linear_mcp(plugin_id=_PLUGIN),
            profile=WorkerProfile(extra_plugins=[_PLUGIN]),
        )
        resolved = resolve_worker_profile(client, None, "claude-native")
        assert resolved is not None
        assert resolved.plugins == (_PLUGIN,)

    def test_role_without_realization_for_harness_contributes_nothing(self) -> None:
        client = make_client(
            bindings=bindings_linear_mcp(harnesses=("codex",)),
            profile=WorkerProfile(),
        )
        assert resolve_worker_profile(client, None, "claude-native") == (
            ResolvedWorkerProfile()
        )
        assert resolve_worker_profile(client, None, "opencode") == (
            ResolvedWorkerProfile()
        )

    def test_unknown_backend_returns_empty_sets(self) -> None:
        client = make_client(
            bindings=bindings_linear_mcp(plugin_id=_PLUGIN), profile=_EXTRAS
        )
        resolved = resolve_worker_profile(client, None, "nope")
        assert resolved is not None
        assert resolved.mcp_servers == ()
        assert resolved.plugins == ()
        assert resolved.skill_sources == (SkillSource.REPO_CLAUDE,)

    def test_local_takes_extras_but_no_role_derived_entries(self) -> None:
        client = make_client(
            bindings=bindings_linear_mcp(plugin_id=_PLUGIN), profile=_EXTRAS
        )
        resolved = resolve_worker_profile(client, None, "local")
        assert resolved is not None
        assert resolved.mcp_servers == tuple(_EXTRAS.extra_mcp_servers)
        assert resolved.plugins == tuple(_EXTRAS.extra_plugins)

    def test_result_is_frozen_and_tuple_typed(self) -> None:
        client = make_client(bindings=bindings_linear_mcp(), profile=_EXTRAS)
        resolved = resolve_worker_profile(client, None, "codex")
        assert resolved is not None
        field = "mcp_servers"
        with pytest.raises(ValidationError):
            setattr(resolved, field, ())
        assert isinstance(resolved.mcp_servers, tuple)
        assert isinstance(resolved.plugins, tuple)
        assert isinstance(resolved.skill_sources, tuple)

    def test_resolver_does_not_mutate_the_client(self) -> None:
        client = make_client(
            LaneConfig(name="fast", worker_profile=WorkerProfile()),
            bindings=bindings_linear_mcp(plugin_id=_PLUGIN),
            profile=_EXTRAS,
        )
        before = client.model_dump()
        for harness in (*_HARNESSES, "local"):
            for lane in (None, "fast"):
                resolve_worker_profile(client, lane, harness)
        assert client.model_dump() == before


class TestLaneOverride:
    _CLIENT_BLOCK = WorkerProfile(extra_mcp_servers=["A"], extra_plugins=["a@m"])
    _LANE_BLOCK = WorkerProfile(extra_mcp_servers=["B"])

    def test_lane_block_replaces_client_block_wholesale(self) -> None:
        client = make_client(
            LaneConfig(name="fast", worker_profile=self._LANE_BLOCK),
            profile=self._CLIENT_BLOCK,
        )
        resolved = resolve_worker_profile(client, "fast", "codex")
        assert resolved == ResolvedWorkerProfile(mcp_servers=("B",))

    def test_empty_lane_block_means_no_extras(self) -> None:
        client = make_client(
            LaneConfig(name="fast", worker_profile=WorkerProfile()),
            profile=self._CLIENT_BLOCK,
        )
        assert resolve_worker_profile(client, "fast", "codex") == (
            ResolvedWorkerProfile()
        )

    @pytest.mark.parametrize("lane", [None, "unknown", "plain"])
    def test_fallback_to_client_block(self, lane: str | None) -> None:
        client = make_client(
            LaneConfig(name="plain"),
            LaneConfig(name="fast", worker_profile=self._LANE_BLOCK),
            profile=self._CLIENT_BLOCK,
        )
        resolved = resolve_worker_profile(client, lane, "codex")
        assert resolved == ResolvedWorkerProfile(mcp_servers=("A",), plugins=("a@m",))

    def test_bindings_still_apply_under_a_lane_block(self) -> None:
        client = make_client(
            LaneConfig(name="fast", worker_profile=self._LANE_BLOCK),
            bindings=bindings_linear_mcp(),
            profile=self._CLIENT_BLOCK,
        )
        resolved = resolve_worker_profile(client, "fast", "codex")
        assert resolved == ResolvedWorkerProfile(mcp_servers=("linear", "B"))

    def test_lane_block_under_profile_less_client_opts_the_lane_in(self) -> None:
        """R15: a lane block opts the lane in even with no client block."""
        client = make_client(
            LaneConfig(name="fast", worker_profile=self._LANE_BLOCK),
            LaneConfig(name="plain"),
        )
        assert client.worker_profile is None
        assert resolve_worker_profile(client, "fast", "codex") == (
            ResolvedWorkerProfile(mcp_servers=("B",))
        )
        for lane in ("plain", None, "unknown"):
            assert resolve_worker_profile(client, lane, "codex") is None

    def test_synthetic_default_lane_falls_back_to_the_client_block(self) -> None:
        """R14: ``effective_lanes`` synthesizes ``default``; it has no block."""
        client = make_client(profile=self._CLIENT_BLOCK)
        assert [ln.name for ln in client.effective_lanes] == ["default"]
        resolved = resolve_worker_profile(client, "default", "codex")
        assert resolved == ResolvedWorkerProfile(mcp_servers=("A",), plugins=("a@m",))


class TestEffectiveWorkerProfile:
    """RFC 0022 P2 (#4105): the public block selector doctor shares with P1."""

    _CLIENT_BLOCK = WorkerProfile(extra_mcp_servers=["A"])
    _LANE_BLOCK = WorkerProfile(extra_mcp_servers=["B"])

    def test_no_block_anywhere_is_none(self) -> None:
        client = make_client(LaneConfig(name="fast"))
        assert effective_worker_profile(client, "fast") is None
        assert effective_worker_profile(client, None) is None

    def test_lane_block_replaces_client_block(self) -> None:
        client = make_client(
            LaneConfig(name="fast", worker_profile=self._LANE_BLOCK),
            profile=self._CLIENT_BLOCK,
        )
        assert effective_worker_profile(client, "fast") == self._LANE_BLOCK

    def test_lane_without_block_falls_back_to_client_block(self) -> None:
        client = make_client(
            LaneConfig(name="plain"),
            LaneConfig(name="fast", worker_profile=self._LANE_BLOCK),
            profile=self._CLIENT_BLOCK,
        )
        assert effective_worker_profile(client, "plain") == self._CLIENT_BLOCK

    def test_lane_block_under_profile_less_client_opts_the_lane_in(self) -> None:
        client = make_client(LaneConfig(name="fast", worker_profile=self._LANE_BLOCK))
        assert effective_worker_profile(client, "fast") == self._LANE_BLOCK
        assert effective_worker_profile(client, None) is None

    @pytest.mark.parametrize("lane", [None, "undeclared", "default"])
    def test_undeclared_lane_uses_client_block(self, lane: str | None) -> None:
        client = make_client(
            LaneConfig(name="fast", worker_profile=self._LANE_BLOCK),
            profile=self._CLIENT_BLOCK,
        )
        assert effective_worker_profile(client, lane) == self._CLIENT_BLOCK


_RESOLVER = "cw.worker_profile"


def _argv_module_files() -> list[Path]:
    files = [SRC_ROOT / "tracker_io" / "_argv.py", SRC_ROOT / "opencode_runner.py"]
    files += sorted(SRC_ROOT.glob("codex_*.py"))
    files += sorted(SRC_ROOT.glob("codex_*/**/*.py"))
    return files


def _names_resolver(node: ast.Import | ast.ImportFrom) -> bool:
    if isinstance(node, ast.Import):
        return any(alias.name == _RESOLVER for alias in node.names)
    if node.module == _RESOLVER:
        return True
    return node.module == "cw" and any(
        alias.name == "worker_profile" for alias in node.names
    )


class TestCeilingNeverGrant:
    def test_argv_modules_do_not_import_the_resolver(self) -> None:
        files = _argv_module_files()
        relative = {path.relative_to(SRC_ROOT).as_posix() for path in files}
        assert "codex_runner.py" in relative
        assert "codex_impl/_argv.py" in relative
        offenders = [
            path.relative_to(SRC_ROOT).as_posix()
            for path in files
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.Import | ast.ImportFrom) and _names_resolver(node)
        ]
        assert offenders == []

    def test_import_matcher_catches_every_form(self) -> None:
        for source in (
            "import cw.worker_profile",
            "from cw.worker_profile import resolve_worker_profile",
            "from cw import worker_profile",
        ):
            node = ast.parse(source).body[0]
            assert isinstance(node, ast.Import | ast.ImportFrom)
            assert _names_resolver(node), source
        for source in (
            "from cw.models.worker_profile import WorkerProfile",
            "import os",
        ):
            node = ast.parse(source).body[0]
            assert isinstance(node, ast.Import | ast.ImportFrom)
            assert not _names_resolver(node), source

    def test_argv_modules_do_not_transitively_load_the_resolver(self) -> None:
        modules = (
            "cw.tracker_io",
            "cw.tracker_io._argv",
            "cw.codex_runner",
            "cw.codex_impl._argv",
            "cw.codex_plan._argv",
            "cw.codex_finalize._argv",
            "cw.codex_review",
            "cw.codex_fix_loop.commit",
            "cw.opencode_runner",
        )
        script = "import importlib, sys\n"
        script += "".join(f"importlib.import_module({m!r})\n" for m in modules)
        script += f"assert {_RESOLVER!r} not in sys.modules, sorted(sys.modules)\n"
        _run_cold(script)

    @pytest.mark.parametrize(
        "builder",
        [
            build_tracker_io_argv,
            build_impl_argv,
            build_plan_argv,
            build_finalize_argv,
            build_codex_run_argv,
            opencode_runner.build_argv,
        ],
        ids=lambda f: f.__qualname__,
    )
    def test_argv_builders_take_no_profile_or_client_parameter(
        self, builder: object
    ) -> None:
        assert callable(builder)
        names = list(inspect.signature(builder).parameters)
        assert names
        assert [n for n in names if "profile" in n or "client" in n] == []

    def test_argv_output_is_unchanged_by_a_profile(self, tmp_path: Path) -> None:
        def _argvs() -> tuple[list[str], list[str]]:
            tracker = build_tracker_io_argv(
                server="linear",
                tools=("get_issue",),
                schema_path=tmp_path / "s.json",
                output_path=tmp_path / "o.json",
                other_servers=("notion",),
            )
            impl = build_impl_argv(
                schema_path=tmp_path / "s.json",
                output_path=tmp_path / "o.json",
                model=None,
                reasoning_effort=None,
                sandbox_mode=SandboxMode.WORKSPACE_WRITE,
                other_servers=("notion",),
            )
            return tracker, impl

        before = _argvs()
        client = make_client(bindings=bindings_linear_mcp(), profile=_EXTRAS)
        assert resolve_worker_profile(client, None, "codex") is not None
        assert _argvs() == before

    def test_module_is_pure(self) -> None:
        tree = ast.parse((SRC_ROOT / "worker_profile.py").read_text(encoding="utf-8"))
        allowed = ("__future__", "enum", "typing", "pydantic", "cw.models")
        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported += [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                imported.append(node.module or "")
        assert imported
        bad = [
            name
            for name in imported
            if not any(name == a or name.startswith(f"{a}.") for a in allowed)
        ]
        assert bad == []
