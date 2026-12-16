"""``cw spawn close`` removes an orchestrator's per-session MCP config (#3170).

Maps to :func:`cw.cli.spawn._spawn_close_impl`.
"""

from __future__ import annotations

from pathlib import Path

from cw.cli.spawn import _spawn_close_impl
from cw.models import HOOK_CONTEXT_RELATIVE_PATH, SessionStatus
from cw.native_daemon import FakeNativeDaemonClient
from cw.orchestrator_session import (
    monitor_launch_args,
    orchestrator_mcp_config_path,
    write_orchestrator_mcp_config,
)
from tests._shared.session_seeding import (
    _make_daemon_session,
    _seed_daemon_session,
    _seed_sessions,
)
from tests._shared.stop_hook_context import _write_hook_context_file


def test_close_removes_orchestrator_mcp_config(
    tmp_path: Path, tmp_config_dir: Path, mock_native_daemon: FakeNativeDaemonClient
) -> None:
    _seed_daemon_session(tmp_path, tmp_config_dir, session_id="orch0001")
    path = write_orchestrator_mcp_config("orch0001", "test-client")

    _spawn_close_impl(session_id="orch0001", native_daemon=mock_native_daemon)

    assert not path.exists()


def test_close_removes_orchestrator_plugin(
    tmp_path: Path, tmp_config_dir: Path, mock_native_daemon: FakeNativeDaemonClient
) -> None:
    _seed_daemon_session(tmp_path, tmp_config_dir, session_id="orch0001")
    path = Path(monitor_launch_args("orch0001", "test-client")[-1])
    assert path.exists()

    _spawn_close_impl(session_id="orch0001", native_daemon=mock_native_daemon)

    assert not path.exists()


def test_close_already_completed_session_still_removes_file(
    mock_native_daemon: FakeNativeDaemonClient,
) -> None:
    _seed_sessions(_make_daemon_session(id="orch0002", status=SessionStatus.COMPLETED))
    path = write_orchestrator_mcp_config("orch0002", "client-a")

    _spawn_close_impl(session_id="orch0002", native_daemon=mock_native_daemon)

    assert not path.exists()


def test_close_without_file_is_noop(
    tmp_path: Path, tmp_config_dir: Path, mock_native_daemon: FakeNativeDaemonClient
) -> None:
    _seed_daemon_session(tmp_path, tmp_config_dir, session_id="plain001")
    path = orchestrator_mcp_config_path("plain001")
    assert not path.exists()

    _spawn_close_impl(session_id="plain001", native_daemon=mock_native_daemon)

    assert not path.exists()
    assert not path.parent.exists()


def test_close_leaves_other_sessions_files(
    mock_native_daemon: FakeNativeDaemonClient,
) -> None:
    _seed_sessions(
        _make_daemon_session(id="orch0003", name="client-a/cw-orchestrator"),
        _make_daemon_session(id="orch0004", name="client-a/cw-orchestrator"),
    )
    closed = write_orchestrator_mcp_config("orch0003", "client-a")
    kept = write_orchestrator_mcp_config("orch0004", "client-a")

    _spawn_close_impl(session_id="orch0003", native_daemon=mock_native_daemon)

    assert not closed.exists()
    assert kept.exists()


# ---------------------------------------------------------------------------
# cw's own hook files in the main checkout (#3967)
# ---------------------------------------------------------------------------


def _cw_files(checkout: Path) -> list[Path]:
    context = checkout / HOOK_CONTEXT_RELATIVE_PATH
    return [context, context.with_name("settings.local.json")]


def test_close_removes_main_checkout_hook_files(
    tmp_path: Path, mock_native_daemon: FakeNativeDaemonClient
) -> None:
    """A legacy session homed on the main checkout loses its files on close."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _write_hook_context_file(ws, workspace_path=ws, session_id="legacy01")
    _seed_sessions(
        _make_daemon_session(id="legacy01", workspace_path=ws, worktree_path=ws)
    )

    _spawn_close_impl(session_id="legacy01", native_daemon=mock_native_daemon)

    assert [p.exists() for p in _cw_files(ws)] == [False, False]


def test_reclose_removes_main_checkout_hook_files(
    tmp_path: Path, mock_native_daemon: FakeNativeDaemonClient
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _seed_sessions(
        _make_daemon_session(
            id="legacy02",
            workspace_path=ws,
            worktree_path=ws,
            status=SessionStatus.COMPLETED,
        )
    )
    _write_hook_context_file(ws, workspace_path=ws, session_id="legacy02")

    _spawn_close_impl(session_id="legacy02", native_daemon=mock_native_daemon)

    assert [p.exists() for p in _cw_files(ws)] == [False, False]


def test_close_of_a_worker_worktree_keeps_its_files(
    tmp_path: Path, mock_native_daemon: FakeNativeDaemonClient
) -> None:
    ws = tmp_path / "ws"
    wt = tmp_path / "wt"
    ws.mkdir()
    wt.mkdir()
    _write_hook_context_file(wt, workspace_path=ws, session_id="worker01")
    _seed_sessions(
        _make_daemon_session(id="worker01", workspace_path=ws, worktree_path=wt)
    )

    _spawn_close_impl(session_id="worker01", native_daemon=mock_native_daemon)

    assert [p.exists() for p in _cw_files(wt)] == [True, True]


def test_close_keeps_files_owned_by_another_session(
    tmp_path: Path, mock_native_daemon: FakeNativeDaemonClient
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _write_hook_context_file(ws, workspace_path=ws, session_id="other001")
    _seed_sessions(
        _make_daemon_session(id="legacy03", workspace_path=ws, worktree_path=ws)
    )

    _spawn_close_impl(session_id="legacy03", native_daemon=mock_native_daemon)

    assert [p.exists() for p in _cw_files(ws)] == [True, True]
