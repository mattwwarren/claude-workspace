"""Tests for ``cw orchestrator-start`` (#295, #3170).

Moved out of ``tests/test_cli.py``. The session subscribes to the
``cw-operator`` channel through a per-session ``--mcp-config`` file, and the
client is inferred from the working directory when ``-c`` is omitted.
"""

from __future__ import annotations

import json
import re
import zipfile
from collections.abc import Callable
from pathlib import Path

import click
import pytest
from click.testing import CliRunner, Result

from cw.cli import main
from cw.config import load_state, state_dir
from cw.exceptions import CwError, SpawnUnregisteredError, WorkerLaunchedError
from cw.models import HOOK_CONTEXT_RELATIVE_PATH, SessionStatus
from cw.native_daemon import FakeNativeDaemonClient
from cw.orchestrator_session import orchestrator_mcp_config_path
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.session_seeding import _make_daemon_session, _seed_sessions
from tests._shared.stop_hook_context import (
    _invoke_hook_command,
    _stop_payload,
    _write_hook_context_file,
)

_SPAWNED_RE = re.compile(r"Spawned orchestrator session: (\S+)")
_UNCONFIRMED_NOTICE = "Push delivery is unconfirmed for this background launch (#4031)"


@pytest.fixture(autouse=True)
def _channel_reachable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default the reachability probe to "up" so no test opens a real socket."""
    monkeypatch.setattr(
        "cw.cli.orchestrate.operator_channel_reachable", lambda *_a, **_k: True
    )


class _AttachRecorder:
    """Stands in for ``attach_session``: records refs, returns a scripted code."""

    def __init__(self, result: int | None = 0) -> None:
        self.result = result
        self.refs: list[str] = []

    def __call__(self, ref: str) -> int | None:
        self.refs.append(ref)
        return self.result


@pytest.fixture
def attach_recorder() -> _AttachRecorder:
    return _AttachRecorder()


@pytest.fixture(autouse=True)
def _no_real_attach(
    monkeypatch: pytest.MonkeyPatch, attach_recorder: _AttachRecorder
) -> None:
    """Default to a non-TTY caller and a recording attach: no test reaches claude."""
    monkeypatch.setattr("cw.cli.orchestrate.stdio_is_tty", lambda: False)
    monkeypatch.setattr("cw.cli.orchestrate.attach_session", attach_recorder)


@pytest.fixture
def daemon(
    mock_native_daemon: FakeNativeDaemonClient, monkeypatch: pytest.MonkeyPatch
) -> FakeNativeDaemonClient:
    monkeypatch.setattr("cw.spawn.get_native_daemon_client", lambda: mock_native_daemon)
    return mock_native_daemon


def _invoke(*args: str) -> Result:
    return CliRunner().invoke(main, ["orchestrator-start", *args])


def _spawned_id(result: Result) -> str:
    match = _SPAWNED_RE.search(result.stdout)
    assert match is not None, result.output
    return match.group(1)


def _orchestrator_files() -> list[Path]:
    target = state_dir() / "orchestrator"
    return sorted(target.glob("*")) if target.exists() else []


# ---------------------------------------------------------------------------
# Launch argv and the per-session MCP config
# ---------------------------------------------------------------------------


def test_launch_argv_loads_cw_operator_via_per_session_mcp_config(
    daemon: FakeNativeDaemonClient, make_git_repo: Callable[..., Path]
) -> None:
    ws = make_git_repo("ws-args")
    write_clients_yaml(ClientSpec("args-client", ws))

    result = _invoke("--client", "args-client")

    assert result.exit_code == 0, result.output
    sid = _spawned_id(result)
    extra = daemon.spawn_extra_args[0]
    assert extra is not None
    # One =-joined token: the flag is variadic, so a separate value token
    # would let it consume the launch prompt that follows.
    assert extra[-5:] == [
        "--agent",
        "cw-orchestrator",
        "--mcp-config",
        str(orchestrator_mcp_config_path(sid)),
        "--dangerously-load-development-channels=server:cw-operator",
    ]
    assert "--strict-mcp-config" not in extra
    assert "server:cw-pr-events" not in extra
    # #3957: a registered orchestrator is exempt from the worker deny.
    assert not any("EnterWorktree" in arg for arg in extra)
    assert daemon.spawn_permission_modes[0] is None


def test_plugin_monitor_scopes_watch_without_channel_or_second_monitor(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    attach_recorder: _AttachRecorder,
) -> None:
    ws = make_git_repo("ws-monitor")
    write_clients_yaml(ClientSpec("watch-client", ws))
    _tty(monkeypatch)
    attach_recorder.result = 0

    def _no_probe(_base_url: str) -> bool:
        pytest.fail("plugin delivery must not probe the channel")

    monkeypatch.setattr("cw.cli.orchestrate.operator_channel_reachable", _no_probe)
    result = _invoke("-c", "watch-client", "--delivery", "plugin-monitor")

    assert result.exit_code == 0, result.output
    assert attach_recorder.refs == ["00000001"]
    sid = _spawned_id(result)
    path = state_dir() / "orchestrator" / f"{sid}.monitor.zip"
    assert _orchestrator_files() == [path]
    extra = daemon.spawn_extra_args[0]
    assert extra is not None
    assert extra[-4:] == ["--agent", "cw-orchestrator", "--plugin-dir", str(path)]
    assert not any("channel" in arg or "mcp-config" in arg for arg in extra[:-1])
    with zipfile.ZipFile(path) as archive:
        manifest = json.loads(archive.read(".claude-plugin/plugin.json"))
    (monitor,) = manifest["experimental"]["monitors"]
    assert monitor["when"] == "always"
    assert (
        monitor["command"] == "cw orchestrate watch --client=watch-client --all-lanes"
    )
    assert "Verify cw-attention" in result.output
    prompt = daemon.spawn_calls[0][1]
    assert "Do not arm or re-arm" in prompt
    assert "`cw dev-queue tasks -c watch-client`" in prompt
    assert "`cw orchestrate retire`" in prompt


@pytest.mark.parametrize("reachable", [True, False])
def test_prompt_reads_state_at_start_and_arms_monitor_only_when_down(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    reachable: bool,
) -> None:
    """The channel is live only (#3972), so the session must read state itself."""
    monkeypatch.setattr(
        "cw.cli.orchestrate.operator_channel_reachable", lambda *_a, **_k: reachable
    )
    ws = make_git_repo("ws-prompt")
    write_clients_yaml(ClientSpec("prompt-client", ws))

    result = _invoke("-c", "prompt-client")

    assert result.exit_code == 0, result.output
    prompt = daemon.spawn_calls[0][1]
    assert "`cw dev-queue tasks -c prompt-client`" in prompt
    assert "`cw orchestrate retire`" in prompt
    assert "live only" in prompt
    assert ("watch Monitor" in prompt) is not reachable
    assert ("until it is up" in prompt) is not reachable
    assert "unconfirmed (#4031)" in prompt
    assert "silence is normal" not in prompt


def test_launch_prompt_is_delivered_after_the_channel_flag(
    daemon: FakeNativeDaemonClient, make_git_repo: Callable[..., Path]
) -> None:
    """#4031: the variadic channel flag must not consume the launch prompt."""
    from cw.native_daemon import _build_spawn_argv

    ws = make_git_repo("ws-argv")
    write_clients_yaml(ClientSpec("argv-client", ws))

    result = _invoke("-c", "argv-client")

    assert result.exit_code == 0, result.output
    prompt = daemon.spawn_calls[0][1]
    argv = _build_spawn_argv(
        mode=daemon.spawn_permission_modes[0],
        extra_args=daemon.spawn_extra_args[0],
        prompt=prompt,
    )
    assert "--bg" in argv
    assert argv[-2] == "--dangerously-load-development-channels=server:cw-operator"
    assert argv[-1] == prompt
    assert prompt.startswith("You are the cw orchestrator session")


def test_mcp_config_file_contents_and_location(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CW_OPERATOR_EVENTS_BASE_URL", "http://127.0.0.1:8790")
    ws = make_git_repo("ws-file")
    write_clients_yaml(ClientSpec("file-client", ws))

    result = _invoke("-c", "file-client")

    assert result.exit_code == 0, result.output
    sid = _spawned_id(result)
    path = state_dir() / "orchestrator" / f"{sid}.mcp.json"
    assert _orchestrator_files() == [path]
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "mcpServers": {
            "cw-operator": {
                "command": "cw",
                "args": ["operator-channel", "proxy", "--client-id", "file-client"],
                "env": {"CW_OPERATOR_EVENTS_BASE_URL": "http://127.0.0.1:8790"},
            }
        }
    }
    assert daemon.spawn_calls


def test_repo_mcp_json_untouched(
    daemon: FakeNativeDaemonClient, make_git_repo: Callable[..., Path]
) -> None:
    ws = make_git_repo("ws-untouched")
    write_clients_yaml(ClientSpec("c", ws))

    result = _invoke("-c", "c")

    assert result.exit_code == 0, result.output
    assert not (ws / ".mcp.json").exists()
    # An orchestrator spawn writes no files under <ws>/.claude/ (#3967), and no
    # MCP config may land there either.
    assert list(ws.rglob("*.mcp.json")) == []
    assert daemon.spawn_calls


def test_unreachable_server_warns_and_still_spawns(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "cw.cli.orchestrate.operator_channel_reachable", lambda *_a, **_k: False
    )
    ws = make_git_repo("ws-down")
    write_clients_yaml(ClientSpec("c", ws))

    result = _invoke("-c", "c")

    assert result.exit_code == 0, result.output
    assert "cw-operator channel server not reachable" in result.stderr
    assert "cw queue-channel serve" in result.stderr
    assert len(daemon.spawn_calls) == 1


def test_reachable_server_prints_no_warning(
    daemon: FakeNativeDaemonClient, make_git_repo: Callable[..., Path]
) -> None:
    ws = make_git_repo("ws-up")
    write_clients_yaml(ClientSpec("c", ws))

    result = _invoke("-c", "c")

    assert result.exit_code == 0, result.output
    assert "not reachable" not in result.stderr
    assert len(daemon.spawn_calls) == 1


@pytest.mark.parametrize("delivery", ["channel", "plugin-monitor"])
def test_spawn_failure_removes_delivery_config(
    delivery: str, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = make_git_repo("ws-fail")
    write_clients_yaml(ClientSpec("c", ws))
    seen: list[Path] = []

    def _boom(**_kwargs: object) -> str:
        seen.extend(_orchestrator_files())
        msg = "spawn failed"
        raise CwError(msg)

    monkeypatch.setattr("cw.cli.orchestrate.spawn_create_impl", _boom)

    result = _invoke("-c", "c", "--delivery", delivery)

    assert result.exit_code != 0
    assert "spawn failed" in result.output
    assert len(seen) == 1
    assert _orchestrator_files() == []


def test_worker_launched_error_keeps_mcp_config(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = make_git_repo("ws-live")
    write_clients_yaml(ClientSpec("c", ws))

    def _boom(**kwargs: object) -> str:
        sid = kwargs["session_id"]
        assert isinstance(sid, str)
        msg = "post-launch"
        raise WorkerLaunchedError(msg, session_id=sid, surface_ref="y")

    monkeypatch.setattr("cw.cli.orchestrate.spawn_create_impl", _boom)

    result = _invoke("-c", "c")

    assert result.exit_code != 0
    assert "post-launch" in result.output
    assert len(_orchestrator_files()) == 1


def test_spawn_unregistered_keeps_mcp_config(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = make_git_repo("ws-unreg")
    write_clients_yaml(ClientSpec("c", ws))
    captured: dict[str, object] = {}

    def _boom(**kwargs: object) -> str:
        captured.update(kwargs)
        msg = "never registered"
        raise SpawnUnregisteredError(msg)

    monkeypatch.setattr("cw.cli.orchestrate.spawn_create_impl", _boom)

    result = _invoke("-c", "c")

    assert result.exit_code != 0
    sid = captured["session_id"]
    assert isinstance(sid, str)
    assert orchestrator_mcp_config_path(sid).exists()


# ---------------------------------------------------------------------------
# Client resolution
# ---------------------------------------------------------------------------


def test_client_provided_used(
    daemon: FakeNativeDaemonClient, make_git_repo: Callable[..., Path]
) -> None:
    ws = make_git_repo("ws-explicit")
    other = make_git_repo("ws-other")
    write_clients_yaml(ClientSpec("other", other), ClientSpec("mytest", ws))

    result = _invoke("--client", "mytest")

    assert result.exit_code == 0, result.output
    assert "client inferred" not in result.stdout
    assert len(daemon.spawn_calls) == 1
    assert daemon.spawn_calls[0][0] == ws


def test_unknown_client_name_fails_listing_configured(tmp_path: Path) -> None:
    ws = tmp_path / "ws-unknown"
    ws.mkdir()
    write_clients_yaml(ClientSpec("real-client", ws))

    result = _invoke("--client", "unknown-name")

    assert result.exit_code != 0
    assert "unknown-name" in result.output
    assert "real-client" in result.output


def test_client_inferred_single_match_prints_inferred_line(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = make_git_repo("ws-first")
    ws = make_git_repo("ws-second")
    write_clients_yaml(ClientSpec("first", first), ClientSpec("second", ws))
    sub = ws / "sub"
    sub.mkdir()
    monkeypatch.chdir(sub)

    result = _invoke()

    assert result.exit_code == 0, result.output
    assert f"client inferred from {sub.resolve()}: second" in result.stdout
    assert daemon.spawn_calls[0][0] == ws


def test_client_inferred_from_dispatch_worktree(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    first = make_git_repo("ws-first")
    ws = make_git_repo("ws-dispatch")
    base = tmp_path / "wt-base"
    wt = base / "dev-3170"
    wt.mkdir(parents=True)
    write_clients_yaml(
        ClientSpec("first", first), ClientSpec("dispatch", ws, worktree_base=base)
    )
    monkeypatch.chdir(wt)

    result = _invoke()

    assert result.exit_code == 0, result.output
    assert "client inferred from" in result.stdout
    assert daemon.spawn_calls[0][0] == ws


def test_client_inferred_nested_warns_naming_both(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outer = make_git_repo("ws-outer")
    inner = make_git_repo("ws-inner", base=outer)
    write_clients_yaml(ClientSpec("outer", outer), ClientSpec("inner", inner))
    monkeypatch.chdir(inner)

    result = _invoke()

    assert result.exit_code == 0, result.output
    assert "'inner'" in result.stderr
    assert "'outer'" in result.stderr
    assert daemon.spawn_calls[0][0] == inner


def test_client_tie_refuses_naming_both_clients_and_path(
    daemon: FakeNativeDaemonClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "shared"
    write_clients_yaml(ClientSpec("a", ws), ClientSpec("b", ws), ensure_workspaces=True)
    monkeypatch.chdir(ws)

    result = _invoke()

    assert result.exit_code != 0
    assert "'a'" in result.output
    assert "'b'" in result.output
    assert str(ws.resolve()) in result.output
    assert daemon.spawn_calls == []
    assert _orchestrator_files() == []


def test_client_no_match_refuses_without_first_client_fallback(
    daemon: FakeNativeDaemonClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_clients_yaml(
        ClientSpec("first", tmp_path / "ws-first"),
        ClientSpec("second", tmp_path / "ws-second"),
        ensure_workspaces=True,
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    result = _invoke()

    assert result.exit_code != 0
    assert "could not infer a client" in result.output
    assert "Configured clients: first, second" in result.output
    assert "defaulting to" not in result.output
    assert daemon.spawn_calls == []


def test_no_clients_configured_message_kept() -> None:
    result = _invoke()

    assert result.exit_code != 0
    assert "No clients configured" in result.output


# ---------------------------------------------------------------------------
# Default attach on a TTY, --detach, and the failure fallback (#3667)
# ---------------------------------------------------------------------------


def _tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cw.cli.orchestrate.stdio_is_tty", lambda: True)


def test_tty_default_attaches_by_short_id(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    attach_recorder: _AttachRecorder,
) -> None:
    ws = make_git_repo("ws-tty")
    write_clients_yaml(ClientSpec("tty-client", ws))
    _tty(monkeypatch)
    attach_recorder.result = 0

    result = _invoke("-c", "tty-client")

    assert result.exit_code == 0, result.output
    assert "Spawned orchestrator session:" in result.stdout
    assert attach_recorder.refs == ["00000001"]
    assert "Ctrl+Z" in result.stdout
    assert "Ctrl+D" in result.stdout


def test_detach_flag_skips_attach_and_prints_command(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    attach_recorder: _AttachRecorder,
) -> None:
    ws = make_git_repo("ws-detach")
    write_clients_yaml(ClientSpec("detach-client", ws))
    _tty(monkeypatch)

    result = _invoke("-c", "detach-client", "--detach")

    assert result.exit_code == 0, result.output
    assert attach_recorder.refs == []
    assert "claude attach 00000001" in result.stdout


def test_non_tty_never_attaches_and_prints_command(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    attach_recorder: _AttachRecorder,
) -> None:
    ws = make_git_repo("ws-nontty")
    write_clients_yaml(ClientSpec("nontty-client", ws))

    result = _invoke("-c", "nontty-client")

    assert result.exit_code == 0, result.output
    assert attach_recorder.refs == []
    assert "claude attach 00000001" in result.stdout


def test_attach_nonzero_prints_command_exit_zero_keeps_session(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    attach_recorder: _AttachRecorder,
) -> None:
    ws = make_git_repo("ws-attach-fail")
    write_clients_yaml(ClientSpec("fail-client", ws))
    _tty(monkeypatch)
    attach_recorder.result = 1

    result = _invoke("-c", "fail-client")

    assert result.exit_code == 0, result.output
    assert "claude attach 00000001" in result.stderr
    sid = _spawned_id(result)
    assert orchestrator_mcp_config_path(sid).exists()
    assert daemon.stop_calls == []


def test_attach_launch_failure_prints_command_exit_zero(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    attach_recorder: _AttachRecorder,
) -> None:
    ws = make_git_repo("ws-attach-missing")
    write_clients_yaml(ClientSpec("missing-client", ws))
    _tty(monkeypatch)
    attach_recorder.result = None

    result = _invoke("-c", "missing-client")

    assert result.exit_code == 0, result.output
    assert "claude attach 00000001" in result.stderr
    sid = _spawned_id(result)
    assert orchestrator_mcp_config_path(sid).exists()
    assert daemon.stop_calls == []


def test_state_lookup_miss_falls_back_to_generic_hint(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    attach_recorder: _AttachRecorder,
) -> None:
    ws = make_git_repo("ws-lookup-miss")
    write_clients_yaml(ClientSpec("miss-client", ws))
    _tty(monkeypatch)

    def _broken() -> None:
        msg = "state unreadable"
        raise CwError(msg)

    monkeypatch.setattr("cw.cli.orchestrate.load_state", _broken)

    result = _invoke("-c", "miss-client")

    assert result.exit_code == 0, result.output
    assert attach_recorder.refs == []
    assert "claude agents" in result.stdout


@pytest.mark.parametrize(
    ("tty", "args"),
    [
        pytest.param(False, (), id="non-tty"),
        pytest.param(True, ("--detach",), id="detach"),
        pytest.param(True, (), id="tty"),
    ],
)
def test_channel_launch_says_push_delivery_is_unconfirmed(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    tty: bool,
    args: tuple[str, ...],
) -> None:
    ws = make_git_repo("ws-notice")
    write_clients_yaml(ClientSpec("notice-client", ws))
    monkeypatch.setattr("cw.cli.orchestrate.stdio_is_tty", lambda: tty)

    result = _invoke("-c", "notice-client", *args)

    assert result.exit_code == 0, result.output
    assert _UNCONFIRMED_NOTICE in result.stdout
    assert "cw dev-queue tasks -c notice-client" in result.stdout
    assert len(daemon.spawn_calls) == 1


def test_unconfirmed_notice_is_printed_before_the_attach(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The attach blocks, so a notice printed after it would come too late."""
    ws = make_git_repo("ws-notice-order")
    write_clients_yaml(ClientSpec("order-client", ws))
    _tty(monkeypatch)

    def _marking_attach(_ref: str) -> int:
        click.echo("ATTACHED")
        return 0

    monkeypatch.setattr("cw.cli.orchestrate.attach_session", _marking_attach)

    result = _invoke("-c", "order-client")

    assert result.exit_code == 0, result.output
    assert daemon.spawn_calls
    assert result.stdout.index(_UNCONFIRMED_NOTICE) < result.stdout.index("ATTACHED")


def test_plugin_monitor_prints_no_unconfirmed_notice(
    daemon: FakeNativeDaemonClient, make_git_repo: Callable[..., Path]
) -> None:
    ws = make_git_repo("ws-notice-plugin")
    write_clients_yaml(ClientSpec("plugin-client", ws))

    result = _invoke("-c", "plugin-client", "--delivery", "plugin-monitor")

    assert result.exit_code == 0, result.output
    assert daemon.spawn_calls
    assert "Verify cw-attention" in result.stdout
    assert "unconfirmed" not in result.output


def test_failed_spawn_prints_no_unconfirmed_notice(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = make_git_repo("ws-notice-fail")
    write_clients_yaml(ClientSpec("c", ws))

    def _boom(**_kwargs: object) -> str:
        msg = "spawn failed"
        raise CwError(msg)

    monkeypatch.setattr("cw.cli.orchestrate.spawn_create_impl", _boom)

    result = _invoke("-c", "c")

    assert result.exit_code != 0
    assert "spawn failed" in result.output
    assert "unconfirmed" not in result.output


def test_help_says_push_delivery_is_unconfirmed_and_how_to_check() -> None:
    result = CliRunner().invoke(
        main, ["orchestrator-start", "--help"], terminal_width=200
    )

    assert result.exit_code == 0, result.output
    text = _whitespace_collapsed(result.output)
    for needle in (
        "#4031",
        "unconfirmed",
        "claude --bg",
        "known to deliver",
        "Channel notifications skipped",
        "mcp-logs-cw-operator/",
    ):
        assert needle in text, needle


def test_detach_in_help() -> None:
    result = CliRunner().invoke(main, ["orchestrator-start", "--help"])
    assert result.exit_code == 0
    assert "--detach" in result.output


def test_tty_attach_real_subprocess_one_launch(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cw.orchestrator_session import attach_session as real_attach
    from tests._tool_fakes import fake_claude_cli, prepend_to_path, restore_real_run

    shim = fake_claude_cli(tmp_path)
    restore_real_run(monkeypatch)
    prepend_to_path(monkeypatch, shim.bin_dir)
    monkeypatch.setattr("cw.cli.orchestrate.attach_session", real_attach)
    _tty(monkeypatch)
    ws = make_git_repo("ws-e2e")
    write_clients_yaml(ClientSpec("e2e-client", ws))

    result = _invoke("-c", "e2e-client")

    assert result.exit_code == 0, result.output
    assert shim.calls == [["attach", "00000001"]]


def test_registers_session_as_orchestrator_with_impl_purpose(
    daemon: FakeNativeDaemonClient, make_git_repo: Callable[..., Path]
) -> None:
    """#3789: the spawned session carries is_orchestrator; purpose stays IMPL."""
    from cw.models import SessionPurpose

    ws = make_git_repo("ws-registers")
    write_clients_yaml(ClientSpec("reg-client", ws))

    result = _invoke("--client", "reg-client")

    assert result.exit_code == 0, result.output
    sess = load_state().find_by_name_or_id(_spawned_id(result))
    assert sess is not None
    assert sess.is_orchestrator is True
    assert sess.purpose is SessionPurpose.IMPL


# ---------------------------------------------------------------------------
# No hook or context files for an orchestrator session (#3967)
# ---------------------------------------------------------------------------


def _cw_files(ws: Path) -> list[Path]:
    """The two files cw's worker spawn writes under ``<ws>/.claude/``."""
    context = ws / HOOK_CONTEXT_RELATIVE_PATH
    return [context, context.with_name("settings.local.json")]


def _whitespace_collapsed(text: str) -> str:
    return " ".join(text.split())


def test_first_stop_does_not_complete_the_orchestrator(
    daemon: FakeNativeDaemonClient,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduction: with the worker hooks written, its own first Stop completed it.

    The daemon fixture patches only ``cw.spawn``'s client; the Stop hook reads
    its own seam, so without this patch ``stop_calls == []`` would pass whether
    or not the hook stopped anything.
    """
    monkeypatch.setattr(
        "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
    )
    ws = make_git_repo("ws-first-stop")
    write_clients_yaml(ClientSpec("stop-client", ws))
    result = _invoke("-c", "stop-client")
    assert result.exit_code == 0, result.output
    sess = load_state().find_by_name_or_id(_spawned_id(result))
    assert sess is not None
    assert sess.surface_ref is not None

    hook = _invoke_hook_command(
        "signal-stop",
        _stop_payload(ws, session_id=f"{sess.surface_ref}-0000-0000-0000-000000000000"),
    )

    assert hook.exit_code == 0, hook.output
    after = load_state().find_by_name_or_id(sess.id)
    assert after is not None
    assert after.status is SessionStatus.ACTIVE
    assert daemon.stop_calls == []


def test_writes_no_hook_or_context_files(
    daemon: FakeNativeDaemonClient, make_git_repo: Callable[..., Path]
) -> None:
    ws = make_git_repo("ws-no-files")
    write_clients_yaml(ClientSpec("nf-client", ws))

    result = _invoke("-c", "nf-client")

    assert result.exit_code == 0, result.output
    assert [p.exists() for p in _cw_files(ws)] == [False, False]
    assert daemon.spawn_calls


def test_operator_settings_local_json_is_left_byte_identical(
    daemon: FakeNativeDaemonClient, make_git_repo: Callable[..., Path]
) -> None:
    ws = make_git_repo("ws-operator-settings")
    write_clients_yaml(ClientSpec("op-client", ws))
    settings = ws / ".claude" / "settings.local.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_bytes(b'{"permissions": {"allow": ["Bash(ls)"]}}\n')

    result = _invoke("-c", "op-client")

    assert result.exit_code == 0, result.output
    assert settings.read_bytes() == b'{"permissions": {"allow": ["Bash(ls)"]}}\n'


def test_guard_cwd_allows_bash_in_the_workspace(
    daemon: FakeNativeDaemonClient, make_git_repo: Callable[..., Path]
) -> None:
    ws = make_git_repo("ws-guard")
    write_clients_yaml(ClientSpec("guard-client", ws))
    assert _invoke("-c", "guard-client").exit_code == 0

    hook = _invoke_hook_command("guard-cwd", {"cwd": str(ws), "tool_name": "Bash"})

    assert hook.exit_code == 0, hook.output


def test_stale_files_of_a_terminal_session_are_removed_at_start(
    daemon: FakeNativeDaemonClient, make_git_repo: Callable[..., Path]
) -> None:
    ws = make_git_repo("ws-stale")
    write_clients_yaml(ClientSpec("stale-client", ws))
    _write_hook_context_file(ws, workspace_path=ws, session_id="old00001")
    _seed_sessions(_make_daemon_session(id="old00001", status=SessionStatus.COMPLETED))

    result = _invoke("-c", "stale-client")

    assert result.exit_code == 0, result.output
    assert [p.exists() for p in _cw_files(ws)] == [False, False]
    assert "warning:" not in result.stderr


def test_files_of_an_unknown_session_are_kept_and_named(
    daemon: FakeNativeDaemonClient, make_git_repo: Callable[..., Path]
) -> None:
    ws = make_git_repo("ws-unknown-owner")
    write_clients_yaml(ClientSpec("unk-client", ws))
    _write_hook_context_file(ws, workspace_path=ws, session_id="ghost001")
    before = [p.read_bytes() for p in _cw_files(ws)]

    result = _invoke("-c", "unk-client")

    assert result.exit_code == 0, result.output
    assert [p.read_bytes() for p in _cw_files(ws)] == before
    stderr = _whitespace_collapsed(result.stderr)
    assert "ghost001" in stderr
    assert str(_cw_files(ws)[0]) in stderr
    assert str(_cw_files(ws)[1]) in stderr
    assert len(daemon.spawn_calls) == 1


def test_files_of_a_live_session_are_kept_and_named(
    daemon: FakeNativeDaemonClient, make_git_repo: Callable[..., Path]
) -> None:
    ws = make_git_repo("ws-live-owner")
    write_clients_yaml(ClientSpec("live-client", ws))
    _write_hook_context_file(ws, workspace_path=ws, session_id="live0001")
    _seed_sessions(_make_daemon_session(id="live0001", status=SessionStatus.ACTIVE))
    before = [p.read_bytes() for p in _cw_files(ws)]

    result = _invoke("-c", "live-client")

    assert result.exit_code == 0, result.output
    assert [p.read_bytes() for p in _cw_files(ws)] == before
    stderr = _whitespace_collapsed(result.stderr)
    assert "live0001" in stderr
    assert "cw spawn close live0001" in stderr
    assert len(daemon.spawn_calls) == 1


def test_help_states_the_idle_stop_limit_and_the_file_policy() -> None:
    result = CliRunner().invoke(main, ["orchestrator-start", "--help"])

    assert result.exit_code == 0, result.output
    text = _whitespace_collapsed(result.output)
    for needle in (
        "about an hour",
        "Ctrl+T",
        "claude agents",
        "#4309",
        "No Stop hook or context file is written",
        "does NOT keep the",
        "dangerously-load-development-channels",
        "start a new one with",
    ):
        assert needle in text, needle
    assert "respawn" not in text
