"""Tests for src/cw/worker_profile_launch.py (RFC 0022 P3, #4106).

The helper's scope, argv, file and single report, then the two spawn
chokepoints that call it (``spawn_create_impl`` and ``_resume_spawn_args``).
"""

from __future__ import annotations

import errno
import json
import logging
import stat
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

import cw.config
import cw.worker_profile_launch as launch
from cw.models import SessionPurpose
from cw.models.orchestrator_config.lane import LaneConfig
from cw.models.worker_profile import WorkerProfile
from cw.session_resume_trigger import _resume_spawn_args
from cw.spawn import spawn_create_impl
from cw.worker_profile_launch import (
    evaluate_worker_profile,
    worker_profile_args,
    worker_profile_scope,
)
from tests._clients_yaml import write_clients_yaml
from tests._doctor_helpers import make_client
from tests._shared.bindings_builders import bindings_github_cli, bindings_linear_mcp
from tests._shared.claude_home_files import (
    clear_host_mcp_overrides,
    write_claude_json,
    write_plugin,
    write_settings,
)
from tests._shared.cli_preflight import _write_tracker_config
from tests._shared.git_repos import git_in
from tests._shared.session_seeding import _make_daemon_session
from tests._tool_fakes import FakeNativeDaemonClient

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.models import ClientConfig
    from cw.models.bindings import Bindings

_LOGGER = "cw.worker_profile_launch"
_STDIO = {"command": "srv", "args": ["--x"]}
_HTTP = {"type": "http", "url": "https://mcp.example.invalid/mcp"}
_NO_DEF = "no definition in local, project or user scope"
_STYLE_ARG = '--settings={"outputStyle": "default"}'
_STRICT = "--strict-mcp-config"
_TRACKER_CAUSE = (
    "profile not applied: tickets route unresolved: no `bindings.tickets` and the"
    " project tracker is not github-issues"
)


@pytest.fixture(autouse=True)
def _no_host_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_host_mcp_overrides(monkeypatch)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    return path


@pytest.fixture
def cwd(tmp_path: Path) -> Path:
    path = tmp_path / "wt"
    path.mkdir()
    return path


def _profiled(
    workspace: Path,
    *lanes: LaneConfig,
    bindings: Bindings | None = None,
    extras: tuple[str, ...] = (),
    name: str = "client-a",
) -> ClientConfig:
    return make_client(
        *lanes,
        name=name,
        workspace_path=workspace,
        bindings=bindings if bindings is not None else bindings_github_cli(),
        profile=WorkerProfile(extra_mcp_servers=list(extras)),
    )


def _args(
    client: ClientConfig,
    cwd: Path,
    lane: str | None = None,
    *,
    purpose: SessionPurpose = SessionPurpose.IMPL,
    orchestrator: bool = False,
) -> list[str]:
    return worker_profile_args(
        client, lane=lane, cwd=cwd, purpose=purpose, orchestrator=orchestrator
    )


def _config_path(relpath: str) -> Path:
    return cw.config.state_dir() / "worker-profile" / relpath


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records if r.name == _LOGGER and r.levelno >= logging.WARNING
    ]


def _report(caplog: pytest.LogCaptureFixture) -> str:
    records = _warnings(caplog)
    assert len(records) == 1
    return records[0].getMessage()


# --- scope -------------------------------------------------------------------


def test_scope_for_client_block(workspace: Path) -> None:
    scope = worker_profile_scope(_profiled(workspace), None)
    assert (scope.label, str(scope.relpath)) == ("client-a", "client-a/client.mcp.json")


def test_scope_for_lane_block_and_undeclared_lane(workspace: Path) -> None:
    lane = LaneConfig(name="web", worker_profile=WorkerProfile())
    plain = LaneConfig(name="plain")
    client = _profiled(workspace, lane, plain)
    web = worker_profile_scope(client, "web")
    assert (web.label, str(web.relpath)) == (
        "client-a/web",
        "client-a/lane.web.mcp.json",
    )
    for other in ("plain", "nope", None):
        assert str(worker_profile_scope(client, other).relpath) == (
            "client-a/client.mcp.json"
        )


def test_scope_quotes_lane_name_with_slash(workspace: Path) -> None:
    lane = LaneConfig(name="a/b c", worker_profile=WorkerProfile())
    scope = worker_profile_scope(_profiled(workspace, lane), "a/b c")
    assert str(scope.relpath) == "client-a/lane.a%2Fb%20c.mcp.json"
    assert scope.label == "client-a/a/b c"


def test_acme_lane_web_and_client_acme_web_get_different_paths(
    workspace: Path,
) -> None:
    lane = LaneConfig(name="web", worker_profile=WorkerProfile())
    acme = _profiled(workspace, lane, name="acme")
    acme_web = _profiled(workspace, name="acme-web")
    paths = {
        worker_profile_scope(acme, "web").relpath,
        worker_profile_scope(acme, None).relpath,
        worker_profile_scope(acme_web, None).relpath,
        worker_profile_scope(acme_web, "web").relpath,
    }
    assert len(paths) == 3  # acme-web's "web" lane has no block: its client file


# --- helper ------------------------------------------------------------------


def test_no_profile_returns_empty_and_touches_nothing(
    workspace: Path, cwd: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    client = make_client(workspace_path=workspace, bindings=bindings_github_cli())
    assert _args(client, cwd) == []
    assert evaluate_worker_profile(client, None, cwd=cwd) is None
    assert not (cw.config.state_dir() / "worker-profile").exists()
    assert [r for r in caplog.records if r.name == _LOGGER] == []


def test_orchestrator_and_orchestrate_purpose_get_no_args(
    workspace: Path, cwd: Path
) -> None:
    client = _profiled(workspace)
    assert _args(client, cwd, orchestrator=True) == []
    assert (
        _args(client, cwd, purpose=SessionPurpose.ORCHESTRATE, orchestrator=True) == []
    )
    assert not (cw.config.state_dir() / "worker-profile").exists()


def test_orchestrate_purpose_alone_gets_no_args(workspace: Path, cwd: Path) -> None:
    client = _profiled(workspace)
    assert _args(client, cwd, purpose=SessionPurpose.ORCHESTRATE) == []
    assert _args(client, cwd) != []


def test_profile_args_are_exactly_three_single_tokens(
    workspace: Path, cwd: Path
) -> None:
    args = _args(_profiled(workspace), cwd)
    path = _config_path("client-a/client.mcp.json")
    assert args == [f"--mcp-config={path}", _STRICT, _STYLE_ARG]


def test_config_file_holds_exactly_resolved_servers_with_modes_0600_and_0700(
    workspace: Path, cwd: Path
) -> None:
    write_claude_json(Path.home(), user_servers={"want": _STDIO, "other": _HTTP})
    _args(_profiled(workspace, extras=("want",)), cwd)
    path = _config_path("client-a/client.mcp.json")
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "mcpServers": {"want": _STDIO}
    }
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.parent.parent.stat().st_mode) == 0o700


def test_existing_directories_are_tightened_to_0700(workspace: Path, cwd: Path) -> None:
    client_dir = _config_path("client-a")
    client_dir.mkdir(parents=True, mode=0o755)
    client_dir.chmod(0o755)
    client_dir.parent.chmod(0o755)
    _args(_profiled(workspace), cwd)
    assert stat.S_IMODE(client_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(client_dir.parent.stat().st_mode) == 0o700


def test_empty_resolved_set_writes_empty_mcp_servers(
    workspace: Path, cwd: Path
) -> None:
    assert _args(_profiled(workspace), cwd) != []
    path = _config_path("client-a/client.mcp.json")
    assert json.loads(path.read_text(encoding="utf-8")) == {"mcpServers": {}}


def test_path_token_is_stable_per_scope_and_content_is_replaced(
    workspace: Path, cwd: Path
) -> None:
    write_claude_json(Path.home(), user_servers={"a": _STDIO, "b": _HTTP})
    first = _args(_profiled(workspace, extras=("a",)), cwd)
    write_claude_json(
        Path.home(), user_servers={"a": {"command": "rotated"}, "b": _HTTP}
    )
    second = _args(_profiled(workspace, extras=("a", "b")), cwd)
    assert first == second
    path = _config_path("client-a/client.mcp.json")
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "mcpServers": {"a": {"command": "rotated"}, "b": _HTTP}
    }
    assert [p.name for p in path.parent.iterdir()] == ["client.mcp.json"]


def test_lane_block_gets_its_own_file_and_lane_without_block_uses_client_file(
    workspace: Path, cwd: Path
) -> None:
    lane = LaneConfig(name="web", worker_profile=WorkerProfile())
    client = _profiled(workspace, lane, LaneConfig(name="plain"))
    assert _args(client, cwd, "web")[0] == (
        f"--mcp-config={_config_path('client-a/lane.web.mcp.json')}"
    )
    assert _args(client, cwd, "plain")[0] == (
        f"--mcp-config={_config_path('client-a/client.mcp.json')}"
    )


def test_unresolved_name_is_omitted_and_reported_once(
    workspace: Path, cwd: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write_claude_json(Path.home(), user_servers={"ok": _STDIO})
    args = _args(_profiled(workspace, extras=("ok", "gone")), cwd)
    assert args != []
    path = _config_path("client-a/client.mcp.json")
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "mcpServers": {"ok": _STDIO}
    }
    assert (
        _report(caplog)
        == f"worker profile client-a: omitted unresolved: gone ({_NO_DEF})"
    )


@pytest.mark.parametrize(
    ("bindings", "plugin_servers", "body"),
    [
        (
            bindings_linear_mcp(harnesses=("claude-native",)),
            None,
            f"profile not applied: tickets unresolved; unresolved: linear ({_NO_DEF})",
        ),
        (
            bindings_linear_mcp(harnesses=(), plugin_id="lin@m"),
            None,
            "profile not applied: tickets unresolved; unresolved: lin@m"
            " (plugin is not installed at user scope)",
        ),
        (
            bindings_linear_mcp(harnesses=(), plugin_id="lin@m"),
            {},
            "profile not applied: tickets unresolved; unresolved: lin@m"
            " (plugin declares no MCP server)",
        ),
        (
            bindings_linear_mcp(harnesses=(), plugin_id="lin@m"),
            {"ok": _HTTP, "bad": "x"},
            "profile not applied: tickets unresolved; unresolved: lin@m"
            " (definition is not an object)",
        ),
        (
            bindings_linear_mcp(),
            None,
            "profile not applied: no claude-native entry in the profile's mcp map",
        ),
    ],
    ids=["server", "plugin-missing", "plugin-no-server", "plugin-partial", "no-entry"],
)
def test_unresolved_tickets_is_not_narrowed(
    workspace: Path,
    cwd: Path,
    caplog: pytest.LogCaptureFixture,
    bindings: Bindings,
    plugin_servers: dict[str, object] | None,
    body: str,
) -> None:
    write_claude_json(Path.home())
    write_settings(Path.home(), {"enabledPlugins": {"lin@m": True}})
    if plugin_servers is not None:
        write_plugin(Path.home(), "lin@m", servers=plugin_servers)
    assert _args(_profiled(workspace, bindings=bindings), cwd) == []
    assert _report(caplog) == f"worker profile client-a: {body}"
    assert not (cw.config.state_dir() / "worker-profile").exists()


def test_resolved_tickets_server_and_plugin_narrow(workspace: Path, cwd: Path) -> None:
    write_claude_json(Path.home(), user_servers={"linear": _HTTP})
    server_bound = bindings_linear_mcp(harnesses=("claude-native",))
    assert _args(_profiled(workspace, bindings=server_bound), cwd) != []
    write_settings(Path.home(), {"enabledPlugins": {"lin@m": True}})
    write_plugin(Path.home(), "lin@m", servers={"issues": _HTTP})
    plugin_bound = bindings_linear_mcp(harnesses=(), plugin_id="lin@m")
    assert _args(_profiled(workspace, bindings=plugin_bound), cwd) != []
    path = _config_path("client-a/client.mcp.json")
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "mcpServers": {"plugin:lin:issues": _HTTP}
    }


def test_cli_gh_tickets_binding_narrows(workspace: Path, cwd: Path) -> None:
    assert _args(_profiled(workspace, bindings=bindings_github_cli()), cwd) != []


def _unbound(workspace: Path, extras: tuple[str, ...] = ()) -> ClientConfig:
    return make_client(
        workspace_path=workspace, profile=WorkerProfile(extra_mcp_servers=list(extras))
    )


def test_absent_binding_on_linear_tracker_is_not_narrowed(
    workspace: Path, cwd: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _write_tracker_config(workspace, "linear")
    assert _args(_unbound(workspace), cwd) == []
    assert _report(caplog) == f"worker profile client-a: {_TRACKER_CAUSE}"


def test_absent_binding_on_github_issues_tracker_narrows(
    workspace: Path, cwd: Path
) -> None:
    _write_tracker_config(workspace, "github-issues")
    assert _args(_unbound(workspace), cwd) != []


def test_absent_binding_on_unset_tracker_is_not_narrowed(
    workspace: Path, cwd: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert _args(_unbound(workspace), cwd) == []
    assert _report(caplog) == f"worker profile client-a: {_TRACKER_CAUSE}"


def test_report_body_for_no_claude_native_entry(workspace: Path, cwd: Path) -> None:
    client = _profiled(workspace, bindings=bindings_linear_mcp(), extras=("gone",))
    evaluation = evaluate_worker_profile(client, None, cwd=cwd)
    assert evaluation is not None
    assert evaluation.servers is None
    assert evaluation.report == (
        "profile not applied: no claude-native entry in the profile's mcp map"
    )


def test_report_body_omits_empty_unresolved_clause(workspace: Path, cwd: Path) -> None:
    evaluation = evaluate_worker_profile(_unbound(workspace), None, cwd=cwd)
    assert evaluation is not None
    assert evaluation.report == _TRACKER_CAUSE
    with_extra = evaluate_worker_profile(_unbound(workspace, ("gone",)), None, cwd=cwd)
    assert with_extra is not None
    assert with_extra.report == f"{_TRACKER_CAUSE}; unresolved: gone ({_NO_DEF})"


@pytest.mark.parametrize("extras", [(), ("gone",)], ids=["no-names", "names"])
def test_report_body_for_write_failure(
    workspace: Path,
    cwd: Path,
    caplog: pytest.LogCaptureFixture,
    extras: tuple[str, ...],
) -> None:
    blocker = cw.config.state_dir() / "worker-profile"
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("not a directory", encoding="utf-8")
    assert _args(_profiled(workspace, extras=extras), cwd) == []
    path = _config_path("client-a/client.mcp.json")
    body = f"profile not applied: could not write {path} (File exists)"
    if extras:
        body += f"; unresolved: gone ({_NO_DEF})"
    record = _warnings(caplog)
    assert len(record) == 1
    assert record[0].getMessage() == f"worker profile client-a: {body}"
    assert record[0].exc_info is None


def test_not_narrowed_spawn_leaves_existing_scope_file_untouched(
    workspace: Path, cwd: Path
) -> None:
    write_claude_json(Path.home(), user_servers={"linear": _HTTP})
    bound = bindings_linear_mcp(harnesses=("claude-native",))
    assert _args(_profiled(workspace, bindings=bound), cwd) != []
    path = _config_path("client-a/client.mcp.json")
    before = path.read_bytes()
    write_claude_json(Path.home())
    assert _args(_profiled(workspace, bindings=bound), cwd) == []
    assert path.read_bytes() == before


def test_managed_config_or_claude_config_dir_is_not_applied(
    workspace: Path,
    cwd: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client = _profiled(workspace)
    managed = tmp_path / "managed-mcp.json"
    managed.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(launch, "_MANAGED_MCP_PATHS", (tmp_path / "absent", managed))
    assert _args(client, cwd) == []
    assert _report(caplog) == (
        f"worker profile client-a: profile not applied: managed MCP config at {managed}"
    )
    caplog.clear()
    monkeypatch.setattr(launch, "_MANAGED_MCP_PATHS", ())
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert _args(client, cwd) == []
    assert _report(caplog) == (
        "worker profile client-a: profile not applied: CLAUDE_CONFIG_DIR is set"
    )


def test_os_error_in_evaluation_is_reported_and_does_not_raise(
    workspace: Path,
    cwd: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boom = PermissionError(errno.EACCES, "permission denied")

    def _raise(*_args: object, **_kwargs: object) -> None:
        raise boom

    monkeypatch.setattr(launch, "select_claude_mcp_servers", _raise)
    client = _profiled(workspace)
    evaluation = evaluate_worker_profile(client, None, cwd=cwd)
    assert evaluation is not None
    assert evaluation.error is boom
    assert evaluation.servers is None
    assert [r for r in caplog.records if r.name == _LOGGER] == []
    assert _args(client, cwd) == []
    records = _warnings(caplog)
    assert len(records) == 1
    assert records[0].getMessage() == (
        "worker profile client-a: profile not applied: "
        "could not read profile sources (permission denied)"
    )
    assert records[0].exc_info is not None
    assert records[0].exc_info[1] is boom


def test_os_error_in_write_is_reported_and_does_not_raise(
    workspace: Path,
    cwd: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(errno.EACCES, "permission denied")

    monkeypatch.setattr(launch, "atomic_write_text", _raise)
    client = _profiled(workspace)
    assert _args(client, cwd) == []
    scope_file = (
        cw.config.state_dir() / "worker-profile" / "client-a" / "client.mcp.json"
    )
    records = _warnings(caplog)
    assert len(records) == 1
    assert records[0].getMessage() == (
        "worker profile client-a: profile not applied: "
        f"could not write {scope_file} (permission denied)"
    )


def test_unexpected_error_propagates(
    workspace: Path, cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bug = RuntimeError("cw bug")

    def _raise(*_args: object, **_kwargs: object) -> None:
        raise bug

    monkeypatch.setattr(launch, "select_claude_mcp_servers", _raise)
    client = _profiled(workspace)
    with pytest.raises(RuntimeError, match="cw bug"):
        evaluate_worker_profile(client, None, cwd=cwd)
    with pytest.raises(RuntimeError, match="cw bug"):
        _args(client, cwd)


def test_successful_narrowing_logs_names_at_debug_only(
    workspace: Path, cwd: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    write_claude_json(Path.home(), user_servers={"b": _STDIO, "a": _HTTP})
    assert _args(_profiled(workspace, extras=("b", "a")), cwd) != []
    records = [r for r in caplog.records if r.name == _LOGGER]
    assert [(r.levelno, r.getMessage()) for r in records] == [
        (logging.DEBUG, "worker profile client-a: narrowed to MCP servers: b, a")
    ]
    caplog.clear()
    assert _args(_profiled(workspace), cwd) != []
    assert [r.getMessage() for r in caplog.records if r.name == _LOGGER] == [
        "worker profile client-a: narrowed to MCP servers: (none)"
    ]


def test_report_never_carries_definition_values(
    workspace: Path, cwd: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secret = {"type": "http", "url": "https://x", "headers": {"A": "SECRET-VALUE"}}
    write_claude_json(
        Path.home(),
        user_servers={"ok": secret, "bad": "SECRET-VALUE"},
        project_root=workspace.resolve(),
        project={"disabledMcpServers": ["off"]},
    )
    _args(_profiled(workspace, extras=("ok", "bad", "off")), cwd)
    assert "SECRET-VALUE" not in _report(caplog)


# --- wiring ------------------------------------------------------------------


def _spawn(
    client: ClientConfig, worktree: Path, extra_args: list[str] | None = None
) -> list[str]:
    daemon = FakeNativeDaemonClient()
    spawn_create_impl(
        client=client,
        worktree=worktree,
        prompt="Do the thing.",
        label=None,
        native_daemon=daemon,
        extra_args=extra_args,
    )
    return list(daemon.spawn_extra_args[0] or [])


def test_profiled_spawn_places_args_before_caller_extras(
    workspace: Path, make_git_repo: Callable[[str], Path]
) -> None:
    worktree = make_git_repo("wt-profiled")
    argv = _spawn(_profiled(workspace), worktree, ["--caller"])
    path = _config_path("client-a/client.mcp.json")
    assert argv == [f"--mcp-config={path}", _STRICT, _STYLE_ARG, "--caller"]


def test_operator_deny_precedes_the_unchanged_profile_args(
    workspace: Path, make_git_repo: Callable[[str], Path]
) -> None:
    config = cw.config.orchestrator_config_file()
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("disallowed_mcp_tools: [a, b]\n", encoding="utf-8")
    argv = _spawn(_profiled(workspace), make_git_repo("wt-profiled-deny"))
    path = _config_path("client-a/client.mcp.json")
    assert argv == [
        "--disallowed-tools=a,b",
        f"--mcp-config={path}",
        _STRICT,
        _STYLE_ARG,
    ]


def test_linked_worktree_combines_skill_and_mcp_narrowing(
    tmp_path: Path, make_git_repo: Callable[[str], Path]
) -> None:
    main = make_git_repo("main")
    worktree = tmp_path / "linked"
    git_in(main, "worktree", "add", "-b", "worker", str(worktree))
    write_claude_json(Path.home(), user_servers={"keep": _STDIO, "other": _HTTP})
    argv = _spawn(_profiled(main, extras=("keep",)), worktree)
    path = _config_path("client-a/client.mcp.json")
    assert argv == [f"--mcp-config={path}", _STRICT, _STYLE_ARG]
    assert json.loads(path.read_text()) == {"mcpServers": {"keep": _STDIO}}
    settings = json.loads((worktree / ".claude" / "settings.local.json").read_text())
    assert settings["disableBundledSkills"] is True
    assert settings["syncClaudeAiPlugins"] is False


@pytest.mark.parametrize("disabled_in_main", [True, False])
def test_linked_spawn_honours_main_disable_but_replaces_old_worker_settings(
    tmp_path: Path, make_git_repo: Callable[[str], Path], disabled_in_main: bool
) -> None:
    main = make_git_repo("main")
    worktree = tmp_path / "linked"
    git_in(main, "worktree", "add", "-b", "worker", str(worktree))
    write_settings(Path.home(), {"enabledPlugins": {"lin@m": True}})
    write_plugin(Path.home(), "lin@m", servers={"issues": _HTTP})
    disabled = {"enabledPlugins": {"lin@m": False}}
    write_settings(worktree, disabled, local=True)
    if disabled_in_main:
        write_settings(main, disabled, local=True)
    bindings = bindings_linear_mcp(harnesses=(), plugin_id="lin@m")
    argv = _spawn(_profiled(main, bindings=bindings), worktree)
    (backup,) = (worktree / ".cw").glob("settings.local.*.backup")
    assert json.loads(backup.read_text()) == disabled
    if disabled_in_main:
        assert argv == []
    else:
        assert _STRICT in argv
        path = _config_path("client-a/client.mcp.json")
        assert json.loads(path.read_text()) == {
            "mcpServers": {"plugin:lin:issues": _HTTP}
        }


def test_unprofiled_spawn_argv_is_unchanged(
    workspace: Path, make_git_repo: Callable[[str], Path]
) -> None:
    client = make_client(workspace_path=workspace, bindings=bindings_github_cli())
    assert _spawn(client, make_git_repo("wt-plain")) == []


def test_worker_settings_are_identical_with_and_without_profile(
    workspace: Path, make_git_repo: Callable[[str], Path]
) -> None:
    plain = make_client(workspace_path=workspace, bindings=bindings_github_cli())
    texts = []
    for client, name in ((plain, "wt-a"), (_profiled(workspace), "wt-b")):
        worktree = make_git_repo(name)
        _spawn(client, worktree)
        text = (worktree / ".claude" / "settings.local.json").read_text(
            encoding="utf-8"
        )
        texts.append(text.replace(str(worktree.resolve()), "<WT>"))
    assert texts[0] == texts[1]


def test_unresolved_profile_still_spawns(
    workspace: Path, make_git_repo: Callable[[str], Path]
) -> None:
    client = _profiled(
        workspace, bindings=bindings_linear_mcp(harnesses=("claude-native",))
    )
    assert _spawn(client, make_git_repo("wt-unresolved")) == []


def _yaml_client(workspace: Path) -> ClientConfig:
    lane = LaneConfig(name="web", worker_profile=WorkerProfile())
    write_clients_yaml(_profiled(workspace, lane))
    return cw.config.load_clients()["client-a"]


def test_daemon_resume_carries_profile_args_for_session_lane(
    workspace: Path, cwd: Path
) -> None:
    client = _yaml_client(workspace)
    session = _make_daemon_session(
        client="client-a", lane="web", worktree_path=cwd, workspace_path=workspace
    )
    extra_args, _ = _resume_spawn_args(session, client)
    path = _config_path("client-a/lane.web.mcp.json")
    assert extra_args[-3:] == [f"--mcp-config={path}", _STRICT, _STYLE_ARG]


def test_only_worker_resume_gets_profile_args(workspace: Path, cwd: Path) -> None:
    client = _yaml_client(workspace)
    user = _make_daemon_session(
        client="client-a",
        lane="web",
        worktree_path=cwd,
        workspace_path=workspace,
    )
    orchestrator = _make_daemon_session(
        client="client-a",
        lane="web",
        is_orchestrator=True,
        worktree_path=cwd,
        workspace_path=workspace,
    )
    assert _STRICT in _resume_spawn_args(user, client)[0]
    extra_args, _ = _resume_spawn_args(orchestrator, client)
    assert _STRICT not in extra_args
    assert not any(arg.startswith("--mcp-config") for arg in extra_args)
