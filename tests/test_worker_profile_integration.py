"""Gated integration tests for the worker-profile spawn (RFC 0022 P3, #4106).

Deselected by default (``-m 'not integration'``); gate 11 and CI run them.
The first test needs no network: it spawns through the fake daemon, reads the
config file the argv names, and launches the tickets stand-in exactly as the
file writes it. The second runs a real ``claude -p`` and is further gated on
``INTEGRATION_REAL_API``.

Each test sets ``HOME`` to a scratch directory itself, because the per-test
HOME isolation stands down when an ``INTEGRATION_*`` gate is set, and the
Claude files under it must be seeded.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from cw.models.worker_profile import WorkerProfile
from cw.native_daemon import FakeNativeDaemonClient
from cw.spawn import spawn_create_impl
from tests._doctor_helpers import make_client
from tests._shared.bindings_builders import bindings_linear_mcp
from tests._shared.claude_home_files import clear_host_mcp_overrides, write_claude_json

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.models import ClientConfig

pytestmark = pytest.mark.integration

_REAL_API = os.environ.get("INTEGRATION_REAL_API", "").strip() not in ("", "0")
_ROOT = Path(__file__).resolve().parent
_SERVER = _ROOT / "_fake_stdio_mcp_server.py"
_HANDSHAKE = _ROOT / "fixtures" / "claude_code_2.1.332_mcp_handshake.jsonl"
_TICKETS = "tickets-stand-in"
_IO_TIMEOUT_SECONDS = 10
_CLAUDE_TIMEOUT_SECONDS = 120
_METHOD_NOT_FOUND = -32601


@pytest.fixture
def scratch_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A seeded scratch HOME: the stand-in plus an unrequested server."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    clear_host_mcp_overrides(monkeypatch)
    stand_in = {"command": sys.executable, "args": [str(_SERVER)]}
    write_claude_json(
        home, user_servers={_TICKETS: stand_in, "unrequested": {"command": "false"}}
    )
    return home


def _client(workspace: Path) -> ClientConfig:
    return make_client(
        workspace_path=workspace,
        bindings=bindings_linear_mcp(server=_TICKETS, harnesses=("claude-native",)),
        profile=WorkerProfile(),
    )


def _profiled_argv(client: ClientConfig, worktree: Path) -> list[str]:
    daemon = FakeNativeDaemonClient()
    spawn_create_impl(
        client=client,
        worktree=worktree,
        prompt="ok",
        label=None,
        native_daemon=daemon,
    )
    return list(daemon.spawn_extra_args[0] or [])


def _config_from(argv: list[str]) -> dict[str, object]:
    (token,) = [a for a in argv if a.startswith("--mcp-config=")]
    path = Path(token.partition("=")[2])
    loaded: dict[str, object] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def _exchange(proc: subprocess.Popen[str], frame: dict[str, object]) -> object:
    assert proc.stdin is not None
    assert proc.stdout is not None
    proc.stdin.write(json.dumps(frame) + "\n")
    proc.stdin.flush()
    if "id" not in frame:
        return None
    response: object = json.loads(proc.stdout.readline())
    return response


def test_profiled_config_holds_resolved_servers_and_stand_in_answers(
    scratch_home: Path,
    tmp_path: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """The argv's config holds exactly the stand-in, which answers when launched."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    argv = _profiled_argv(_client(workspace), make_git_repo("wt-integration"))
    servers = _config_from(argv)["mcpServers"]
    assert isinstance(servers, dict)
    assert list(servers) == [_TICKETS]
    entry = servers[_TICKETS]
    frames = [
        json.loads(line)
        for line in _HANDSHAKE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    with subprocess.Popen(
        [entry["command"], *entry["args"]],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            replies = [_exchange(proc, frame) for frame in frames]
            listed = _exchange(
                proc, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )
            called = _exchange(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "ping_strict", "arguments": {}},
                },
            )
        finally:
            assert proc.stdin is not None
            proc.stdin.close()
            proc.wait(timeout=_IO_TIMEOUT_SECONDS)
    discover, initialized, notification = replies
    assert isinstance(discover, dict)
    assert discover["error"]["code"] == _METHOD_NOT_FOUND
    assert isinstance(initialized, dict)
    assert "serverInfo" in initialized["result"]
    assert notification is None
    assert isinstance(listed, dict)
    assert [t["name"] for t in listed["result"]["tools"]] == ["ping_strict"]
    assert isinstance(called, dict)
    assert called["result"]["content"][0]["text"] == "pong"


@pytest.mark.skipif(not _REAL_API, reason="INTEGRATION_REAL_API not set")
@pytest.mark.skipif(shutil.which("claude") is None, reason="claude not on PATH")
def test_real_claude_connects_only_to_the_stand_in(
    scratch_home: Path,
    tmp_path: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    worktree = make_git_repo("wt-real-claude")
    argv = _profiled_argv(_client(workspace), worktree)
    profile_tokens = [a for a in argv if not a.startswith("--disallowed-tools")]
    result = subprocess.run(
        [
            "claude",
            "-p",
            "--verbose",
            "--output-format",
            "stream-json",
            *profile_tokens,
            "reply ok",
        ],
        cwd=worktree,
        capture_output=True,
        text=True,
        timeout=_CLAUDE_TIMEOUT_SECONDS,
        check=False,
    )
    events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    (init,) = [e for e in events if e.get("subtype") == "init"]
    assert init["output_style"] == "default"
    assert [(s["name"], s["status"]) for s in init["mcp_servers"]] == [
        (_TICKETS, "connected")
    ]
