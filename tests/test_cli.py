"""Tests for cw.cli - Click CLI dispatcher."""

from __future__ import annotations

import fcntl
import io
import json
import logging
import os
import re
import shlex
import subprocess
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import ANY, MagicMock, patch

import click
import pytest
from click.testing import CliRunner, Result
from freezegun import freeze_time

from cw._flock import SESSIONS_LOCK_TIMEOUT_ENV
from cw._util import claude_project_dir
from cw.auto_dev_result import (
    _CLOSE_SENTINEL,
    _OPEN_SENTINEL,
    BLOCKER_REASON_SCHEMA_VERSION_UNSUPPORTED,
    IMPL_COMMENTS_UNREADABLE_AFTER_REGRESS_BLOCKER_REASON,
)
from cw.cli import main
from cw.cli._base import (
    _complete_client,
    _complete_session,
    _configure_logging,
    print_fixed_width_table,
)
from cw.cli._sentinels import _sentinel_frame_after
from cw.cli.sessions import _display_sessions, _display_status
from cw.cli.sprint import _resolve_version
from cw.config import (
    clients_file,
    init_client,
    load_clients,
    load_state,
    orchestrator_config_file,
    save_state,
)
from cw.events import read_events
from cw.exceptions import CwError, SprintApplyError
from cw.models import (
    PARK_COMMENT_MARKER_KEY,
    PARK_ON_ABANDONED_EXIT_KEY,
    STAGED_EMIT_RESULT_KEY,
    ClientConfig,
    CwState,
    LaneConcurrencyOverride,
    LaneConfig,
    LastResultSource,
    OrchestratorEventType,
    ParkCommentMarker,
    Session,
    SessionPurpose,
    SessionStatus,
    Stage,
    TicketTask,
)
from cw.models.pr_ref import PrRef
from cw.onboarding import MergeDefault, MergeOutcome
from cw.setup_record import MergeDefaultSetup, record_path
from cw.sprint import AppliedBuildout, BuildoutPlan
from tests._adopt_pr_helpers import make_repair_feedback
from tests._cli_review_helpers import _enter_operator_machine
from tests._clients_yaml import ClientSpec, staged_client, write_clients_yaml
from tests._reconcile_helpers import (
    SCOPE_GUARD_FILES,
    SCOPE_GUARD_LINES,
    _inflate_scope,
    _make_stale_base_repo,
    _stage_complete_payload,
    _ul_record,
    _write_transcript_records,
)
from tests._shared.cli_preflight import _write_project_config_yaml
from tests._shared.default_paths import default_path
from tests._shared.git_repos import git_in
from tests._shared.scope_park_builders import RECOVERY_ONLY_FIELDS
from tests._shared.session_seeding import (
    _audit_failure_logged,
    _fail_audit_append,
    _make_daemon_session,
    _patch_ticks,
    _seed_daemon_session,
)
from tests._shared.stop_hook_context import _write_stop_hook_transcript
from tests._tool_fakes import FakeGhCli
from tests.test_onboarding import NO_MAIN_CHECKOUT, build_layout
from tests.test_result import _valid_payload
from tests.test_sprint import CONFIG_YAML, MINIMAL_RFC, _plan

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from cw.models import QueueItemStatus
    from cw.models.review_feedback import ReviewFeedback
    from cw.native_daemon import FakeNativeDaemonClient


def _frame_tool_result_record(
    text: str, timestamp: str | None = None
) -> dict[str, object]:
    """A ``tool_result`` transcript record carrying *text* (#731 path, #2135).

    The shape the sentinel scan reads a Bash-emitted frame out of: a ``user``
    record whose message content holds a ``tool_result`` block. ``_ul_record``
    only builds assistant ``text`` records, so the frame guard's tool_result
    cases need this second builder. The ``timestamp`` key is omitted entirely
    when *timestamp* is None -- that absence is itself a guard case.
    """
    record: dict[str, object] = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_frame",
                    "content": text,
                    "is_error": False,
                }
            ],
        },
    }
    if timestamp is not None:
        record["timestamp"] = timestamp
    return record


# Marker sentinels for TestSignalStop._seed_park_case (#2135). Distinct
# objects rather than None/"" so "write a well-formed marker", "omit the key"
# and "write this literal value" stay three separable intents -- a malformed
# case genuinely needs to write ``None`` as the key's value.
_CURRENT_MARKER = object()
_NO_MARKER = object()
# The stage the seeded RUNNING row carries. The marker's stage must equal it;
# the stale-marker cases vary the marker's, never the row's.
_PARK_ROW_STAGE = Stage.PLAN
# A marker instant inside the frozen Stop clock's leg (_invoke_stop freezes at
# 00:05:00Z), so a transcript record can be placed either side of it.
_PARK_POSTED_AT = "2026-01-01T00:03:00+00:00"
_PARK_BEFORE = "2026-01-01T00:02:00+00:00"
_PARK_AFTER = "2026-01-01T00:04:00+00:00"
# A frame-free record stamped before the marker: the transcript exists and
# reads cleanly, so the frame guard permits the park. Cases that need the
# park to fire pass this rather than None, because "no transcript at all"
# defers (A11).
_PARK_BENIGN_RECORDS: list[dict[str, object]] = [
    {
        "type": "assistant",
        "timestamp": _PARK_BEFORE,
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "Working on it."}],
        },
    }
]


def _park_marker_extra(
    session_id: str,
    marker: object,
    overrides: dict[str, object] | None,
    stage: Stage = _PARK_ROW_STAGE,
) -> dict[str, object] | None:
    """Build the ``extra`` context keys for a seeded park marker (#2135).

    *stage* defaults to :data:`_PARK_ROW_STAGE` (the plan-stage row every
    existing case seeds); a caller seeding a different stage's RUNNING row
    (#2228 -- ``Stage.REVIEW``) passes it explicitly so the marker's own
    ``stage`` still covers the row, since ``_park_if_abandoned`` checks the
    two for equality.
    """
    if marker is _NO_MARKER:
        return None
    if marker is not _CURRENT_MARKER:
        return {PARK_COMMENT_MARKER_KEY: marker}
    payload: dict[str, object] = ParkCommentMarker(
        ticket_id=TestSignalStop.SEED_TICKET_ID,
        stage=stage,
        session_id=session_id,
        posted_at=datetime.fromisoformat(_PARK_POSTED_AT),
    ).model_dump(mode="json")
    if overrides:
        payload.update(overrides)
    return {PARK_COMMENT_MARKER_KEY: payload}


def _sentinel_payload(text: str, **overrides: object) -> dict[str, object]:
    """The JSON body of a framed ``AUTO_DEV_RESULT`` fixture, as a dict (#2458).

    Lets the emit_cli Stop-hook cases stage the exact payloads the transcript
    cases below already parse, as a ``session.last_result`` a prior ``cw
    result emit`` wrote -- *overrides* then adjusts individual fields.
    """
    body = text.removeprefix(_OPEN_SENTINEL).removesuffix(_CLOSE_SENTINEL)
    payload: dict[str, object] = json.loads(body)
    payload.update(overrides)
    return payload


def _user_prose_record(text: str, timestamp: str | None = None) -> dict[str, object]:
    """A ``user`` prose record the sentinel scan deliberately skips (#2135).

    The paired negative of ``_frame_tool_result_record``: a frame literal
    quoted only in user prose is invisible to the sentinel scan, so the frame
    guard -- which walks the same record set -- must not see it either.
    """
    record: dict[str, object] = {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }
    if timestamp is not None:
        record["timestamp"] = timestamp
    return record


class TestCli:
    def test_version(self) -> None:
        from cw import __version__

        runner = CliRunner()
        result = runner.invoke(main, ["--version"])
        assert result.exit_code == 0
        assert __version__ in result.output

    def test_resolve_version_from_metadata(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import cw

        def _fake(name: str) -> str:
            return "9.9.9"

        monkeypatch.setattr(cw, "version", _fake)
        assert cw._resolve_version() == "9.9.9"

    def test_resolve_version_fallback_when_not_installed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from importlib.metadata import PackageNotFoundError

        import cw

        def _raise(name: str) -> str:
            raise PackageNotFoundError(name)

        monkeypatch.setattr(cw, "version", _raise)
        assert cw._resolve_version() == "0.0.0+unknown"

    def test_help(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["--help"])
        assert result.exit_code == 0
        assert "Claude Workspace" in result.output

    _REMOVED_INTERACTIVE_COMMANDS = ("start", "bg", "resume", "done", "watch", "daemon")
    _KEPT_INSPECTION_COMMANDS = ("list", "status", "peek")

    def test_removed_interactive_commands_not_registered(self) -> None:
        # RFC 0013 A1 (D-A1): the interactive session commands are removed
        # outright, with no stub or deprecation no-op. ``main`` is a LazyGroup
        # (#2934), so check both the static map and what Click resolves.
        from cw.cli._lazy import LAZY_COMMANDS

        ctx = click.Context(main)
        for name in self._REMOVED_INTERACTIVE_COMMANDS:
            assert name not in LAZY_COMMANDS, f"{name!r} still in LAZY_COMMANDS"
            assert main.get_command(ctx, name) is None, f"{name!r} still resolves"
        for name in self._KEPT_INSPECTION_COMMANDS:
            assert main.get_command(ctx, name) is not None, f"{name!r} missing"

    def test_help_lists_none_of_removed_commands(self) -> None:
        result = CliRunner().invoke(main, ["--help"])
        assert result.exit_code == 0
        listed: set[str] = set()
        in_block = False
        for line in result.output.splitlines():
            if line.strip() == "Commands:":
                in_block = True
                continue
            if in_block and line.startswith("  ") and line.strip():
                listed.add(line.split()[0])
        for name in self._REMOVED_INTERACTIVE_COMMANDS:
            assert name not in listed, f"{name!r} still listed in --help"
        assert set(self._KEPT_INSPECTION_COMMANDS) <= listed

    def test_list_dispatches(self) -> None:
        runner = CliRunner()
        with patch("cw.cli.sessions._display_sessions") as mock_list:
            runner.invoke(main, ["list"])
            mock_list.assert_called_once()

    def test_status_dispatches(self) -> None:
        runner = CliRunner()
        with patch("cw.cli.sessions._display_status") as mock_status:
            runner.invoke(main, ["status"])
            mock_status.assert_called_once()

    def test_config_dispatches(self) -> None:
        runner = CliRunner()
        with patch("cw.cli.config_cmds.show_config") as mock_config:
            runner.invoke(main, ["config"])
            mock_config.assert_called_once()


class TestLogging:
    """Logging handler configuration at the CLI entrypoint (#423).

    These tests drive ``_configure_logging`` against a root logger whose
    handlers have been cleared to simulate a fresh ``cw`` process. They
    deliberately do NOT rely on global log capture under pytest, and they
    restore the root logger's handlers/level afterward so they never leak
    state into the rest of the suite (the ``force=True`` regression that
    hung the suite).
    """

    @staticmethod
    @contextmanager
    def _fresh_root_logger() -> Iterator[logging.Logger]:
        root = logging.getLogger()
        saved_handlers = root.handlers[:]
        saved_level = root.level
        root.handlers.clear()
        try:
            yield root
        finally:
            root.handlers.clear()
            root.handlers.extend(saved_handlers)
            root.setLevel(saved_level)

    def test_installs_stderr_handler_by_default(self) -> None:
        with self._fresh_root_logger() as root:
            _configure_logging(0)
            stream_handlers = [
                h
                for h in root.handlers
                if isinstance(h, logging.StreamHandler) and h.stream is sys.stderr
            ]
            assert stream_handlers, "no stderr handler installed"
            assert root.level == logging.WARNING

    def test_verbose_flag_sets_info_level(self) -> None:
        with self._fresh_root_logger() as root:
            _configure_logging(1)
            assert root.level == logging.INFO

    def test_double_verbose_flag_sets_debug_level(self) -> None:
        with self._fresh_root_logger() as root:
            _configure_logging(2)
            assert root.level == logging.DEBUG

    def test_emitted_warning_reaches_stderr(self) -> None:
        """A WARNING emitted after configuration is written to stderr."""
        with self._fresh_root_logger():
            stream = io.StringIO()
            with patch.object(sys, "stderr", stream):
                _configure_logging(0)
                logging.getLogger("cw.test_sentinel").warning("sentinel-423")
        assert "sentinel-423" in stream.getvalue()

    def test_no_handler_installed_at_import_time(self) -> None:
        """Importing cw.cli must NOT configure logging.

        Checked in a fresh subprocess so the assertion observes a pristine
        interpreter and never mutates this process's ``sys.modules`` / logging
        state. An in-process pop+reimport of ``cw.cli`` corrupts the rest of
        the suite, so isolation via subprocess is required here.
        """
        code = (
            "import logging, cw.cli, sys; "
            "sys.exit(1 if logging.getLogger().handlers else 0)"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0, (
            f"cw.cli configured logging at import time: {result.stderr.decode()}"
        )


class TestUpgradeWorkers:
    def test_happy_path(self) -> None:
        runner = CliRunner()
        completed = SimpleNamespace(
            returncode=0, stdout="Respawned 3 workers\n", stderr=""
        )
        with patch(
            "cw.cli.maintenance._upgrade_workers.subprocess.run", return_value=completed
        ) as mock_run:
            result = runner.invoke(main, ["upgrade-workers"])
            mock_run.assert_called_once_with(
                ["claude", "respawn", "--all"],
                capture_output=True,
                text=True,
                check=False,
            )
            assert result.exit_code == 0
            assert "Respawned 3 workers" in result.output

    def test_subprocess_nonzero_propagates_exit_code(self) -> None:
        runner = CliRunner()
        completed = SimpleNamespace(returncode=2, stdout="", stderr="boom\n")
        with patch(
            "cw.cli.maintenance._upgrade_workers.subprocess.run", return_value=completed
        ):
            result = runner.invoke(main, ["upgrade-workers"])
            assert result.exit_code == 2
            assert "boom" in result.output

    def test_claude_not_on_path(self) -> None:
        runner = CliRunner()
        with patch(
            "cw.cli.maintenance._upgrade_workers.subprocess.run",
            side_effect=FileNotFoundError(2, "No such file or directory", "claude"),
        ):
            result = runner.invoke(main, ["upgrade-workers"])
            assert result.exit_code != 0
            assert "claude" in result.output
            assert "not found" in result.output

    def test_help_mentions_respawn(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["upgrade-workers", "--help"])
        assert result.exit_code == 0
        assert "respawn" in result.output


def test_spawn_help_headless_text_makes_no_timeout_promise() -> None:
    """``cw spawn --help`` must not promise the ADR-0014-removed TIMED_OUT budget."""
    result = CliRunner().invoke(main, ["spawn", "--help"])
    assert result.exit_code == 0
    out = " ".join(result.output.split())
    assert "30-min" not in out
    assert "TIMED_OUT" not in out
    assert "AUTO_DEV_RESULT" in out


class TestSignalStop:
    """Tests for the `cw signal-stop` Stop-hook handler (issue #147)."""

    SEED_TICKET_ID = "137"
    """Default ticket_id stamped into the seeded cw-context.json. Tests that
    assert event payload propagation reference this constant rather than the
    bare string."""

    def _seed_session(self, tmp_path: Path, sess_id: str = "sess-147") -> Session:
        # Seed ACTIVE: a freshly-spawned DAEMON session is ACTIVE until the
        # Stop hook fires. After issue #165 Phase B the idempotency guard
        # covers IDLE too, so seeding IDLE would short-circuit every Stop
        # hook test that exercises the active → completed flow.
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        worktree = tmp_path / "worktree"
        worktree.mkdir(parents=True, exist_ok=True)
        session = _make_daemon_session(
            id=sess_id,
            name="test-client/auto-dev/137",
            client="test-client",
            workspace_path=workspace,
            worktree_path=worktree,
            surface_ref=None,
            started_at=datetime.now(UTC),
        )
        state = load_state()
        state.sessions.append(session)
        save_state(state)
        return session

    def _write_context(
        self,
        worktree: Path,
        *,
        session_id: str,
        ticket_id: str | None = SEED_TICKET_ID,
    ) -> None:
        claude_dir = worktree / ".claude"
        claude_dir.mkdir(parents=True, exist_ok=True)
        (claude_dir / "cw-context.json").write_text(
            json.dumps(
                {
                    "session_id": session_id,
                    "session_name": "test-client/auto-dev/137",
                    "client": "test-client",
                    "purpose": "impl",
                    "ticket_id": ticket_id,
                }
            )
        )

    def test_happy_path_emits_event_and_completes_session(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        session = self._seed_session(tmp_path)
        assert session.worktree_path is not None
        worktree = session.worktree_path
        self._write_context(worktree, session_id=session.id)
        hook_stdin = json.dumps(
            {
                "session_id": "claude-uuid-abc",
                "cwd": str(worktree),
                "hook_event_name": "Stop",
                "last_assistant_message": "all done",
            }
        )

        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        state = load_state()
        updated = next(s for s in state.sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        assert updated.claude_session_id == "claude-uuid-abc"

        events = read_events(
            consumer="test-signal-stop",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert any(
            e.payload.get("session_id") == session.id
            and e.payload.get("ticket_id") == self.SEED_TICKET_ID
            for e in events
        )

    def test_idempotent_when_already_completed(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        session = self._seed_session(tmp_path)
        session.status = SessionStatus.COMPLETED
        state = load_state()
        state.sessions = [session]
        save_state(state)
        assert session.worktree_path is not None
        worktree = session.worktree_path
        self._write_context(worktree, session_id=session.id)
        hook_stdin = json.dumps({"session_id": "c-uuid", "cwd": str(worktree)})

        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0

        events = read_events(
            consumer="test-idem",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert not any(e.payload.get("session_id") == session.id for e in events)

    def test_missing_context_file_is_noop(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        worktree = tmp_path / "no-context"
        worktree.mkdir()
        hook_stdin = json.dumps({"cwd": str(worktree), "session_id": "c-uuid"})

        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0

        events = read_events(
            consumer="test-missing-ctx",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert events == []

    def test_malformed_stdin_is_noop(self, tmp_config_dir: Path) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input="not json at all")
        assert result.exit_code == 0

    def test_empty_stdin_is_noop(self, tmp_config_dir: Path) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input="")
        assert result.exit_code == 0

    def test_cwd_not_string_is_noop(self, tmp_config_dir: Path) -> None:
        # Hook payload with non-string cwd → silent no-op.
        runner = CliRunner()
        result = runner.invoke(
            main,
            ["signal-stop"],
            input=json.dumps({"cwd": 42, "session_id": "x"}),
        )
        assert result.exit_code == 0

    def test_corrupt_context_file_is_noop(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        worktree = tmp_path / "bad-ctx"
        (worktree / ".claude").mkdir(parents=True)
        (worktree / ".claude" / "cw-context.json").write_text("{not valid json")
        hook_stdin = json.dumps({"cwd": str(worktree), "session_id": "c-uuid"})

        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0

    def test_context_not_dict_is_noop(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        worktree = tmp_path / "list-ctx"
        (worktree / ".claude").mkdir(parents=True)
        # Valid JSON, but a list rather than a dict.
        (worktree / ".claude" / "cw-context.json").write_text("[1, 2, 3]")
        hook_stdin = json.dumps({"cwd": str(worktree), "session_id": "c-uuid"})

        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0

    def test_context_missing_session_id_is_noop(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        worktree = tmp_path / "no-sid"
        (worktree / ".claude").mkdir(parents=True)
        (worktree / ".claude" / "cw-context.json").write_text(
            json.dumps({"client": "c", "ticket_id": "1"})  # no session_id
        )
        hook_stdin = json.dumps({"cwd": str(worktree), "session_id": "c-uuid"})

        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0

    def test_stdin_read_oserror_is_noop(self, tmp_config_dir: Path) -> None:
        """Direct-call the underlying callback with stdin raising OSError.

        CliRunner.invoke installs its own sys.stdin wrapper that out-races a
        patch on ``cw.cli._hook_io.sys.stdin``, so this case is exercised by
        calling the command's callback directly with a fake stdin instead.
        The actual stdin read lives in ``cw.cli._hook_io`` (shared with the
        ``agent-spawn-pre`` PreToolUse hook), not in ``cw.cli.sessions``.
        """

        class _RaisingStdin:
            def read(self) -> str:
                error_msg = "broken pipe"
                raise OSError(error_msg)

        command = main.get_command(click.Context(main), "signal-stop")
        assert command is not None
        callback = command.callback
        assert callable(callback)
        with patch("cw.cli._hook_io.sys.stdin", _RaisingStdin()):
            callback()

    def test_stops_native_bg_session_on_daemon_origin(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """signal-stop calls claude stop on a DAEMON session's short id.

        Without this cleanup the native bg session lingers in the daemon
        roster after its agent turn ends (Claude treats it as idle), and
        roster.json grows unbounded across dispatches — the exact failure
        mode GitHub issue #150 set out to retire. The Stop hook fires
        once per turn so the cleanup must live in signal-stop itself,
        not in a separate sweeper.
        """
        from cw.native_daemon import FakeNativeDaemonClient

        session = self._seed_session(tmp_path, sess_id="sess-stop")
        assert session.worktree_path is not None
        worktree = session.worktree_path
        # Register a short id with the fake daemon and stamp it on the
        # session — this mirrors what spawn_create_impl does in production.
        daemon = FakeNativeDaemonClient()
        short_id = daemon.spawn_bg(cwd=worktree, prompt="seed")
        state = load_state()
        target = next(s for s in state.sessions if s.id == session.id)
        target.surface_ref = short_id
        save_state(state)
        self._write_context(worktree, session_id=session.id)

        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": f"{short_id}-full-uuid",
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        assert daemon.stop_calls == [short_id]
        assert daemon.list_live_session_short_ids() == set()

    def test_does_not_stop_mismatched_surface(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A stale Stop hook cannot terminate another worker."""
        from cw.native_daemon import FakeNativeDaemonClient

        session = self._seed_session(tmp_path, sess_id="sess-user")
        state = load_state()
        target = next(s for s in state.sessions if s.id == session.id)
        target.surface_ref = "tmux-pane-3"
        save_state(state)
        assert session.worktree_path is not None
        self._write_context(session.worktree_path, session_id=session.id)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {"session_id": "claude-uuid", "cwd": str(session.worktree_path)}
        )
        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0

        assert daemon.stop_calls == []

    def test_signal_stop_defers_when_background_tasks_pending(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A Stop hook with pending background_tasks must NOT complete.

        Dispatching a ``run_in_background: true`` subagent ends the parent's
        turn while the subagent is still running. The Stop hook fires with
        a populated ``background_tasks`` list; we must leave the session
        in its current status so the parent isn't killed mid-flight.
        See issue #151.
        """
        from cw.native_daemon import FakeNativeDaemonClient

        session = self._seed_session(tmp_path, sess_id="sess-bg")
        # The defers path needs a surface_ref so the regression assertion
        # below can prove daemon.stop wasn't called against any roster id.
        state = load_state()
        target = next(s for s in state.sessions if s.id == session.id)
        target.surface_ref = "claude-short-id"
        save_state(state)
        assert session.worktree_path is not None
        worktree = session.worktree_path
        self._write_context(worktree, session_id=session.id)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        # Snapshot session state pre-call. The deferral path must leave it
        # byte-for-byte unchanged; asserting individual fields would mask
        # a regression that mutates some other field.
        pre_state = load_state()
        pre_target = next(s for s in pre_state.sessions if s.id == session.id)
        pre_snapshot = pre_target.model_dump()

        hook_stdin = json.dumps(
            {
                "session_id": "claude-short-id-uuid",
                "cwd": str(worktree),
                "hook_event_name": "Stop",
                "background_tasks": [
                    {"id": "task-1", "description": "Plan subagent running"},
                ],
            }
        )
        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        # Deferral must not mutate session state. Whole-object snapshot
        # compare catches any field drift, not just status / claude_session_id.
        post_state = load_state()
        post_target = next(s for s in post_state.sessions if s.id == session.id)
        assert post_target.model_dump() == pre_snapshot

        # No SESSION_COMPLETED event must have been emitted.
        events = read_events(
            consumer="test-bg-defer",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert not any(e.payload.get("session_id") == session.id for e in events)

        # native_daemon.stop must NOT have been called.
        assert daemon.stop_calls == []

    def test_signal_stop_proceeds_when_background_tasks_empty_list(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """An empty background_tasks list is treated as no pending work."""
        session = self._seed_session(tmp_path, sess_id="sess-bg-empty")
        assert session.worktree_path is not None
        worktree = session.worktree_path
        self._write_context(worktree, session_id=session.id)
        hook_stdin = json.dumps(
            {
                "session_id": "claude-uuid-empty",
                "cwd": str(worktree),
                "hook_event_name": "Stop",
                "background_tasks": [],
            }
        )

        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        state = load_state()
        updated = next(s for s in state.sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        assert updated.claude_session_id == "claude-uuid-empty"

        events = read_events(
            consumer="test-bg-empty",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert any(
            e.payload.get("session_id") == session.id
            and e.payload.get("ticket_id") == self.SEED_TICKET_ID
            for e in events
        )

    def test_signal_stop_proceeds_when_background_tasks_absent(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Payload without a background_tasks key behaves like no pending work.

        Explicit coverage so a future payload-normalization step can't
        silently regress the contract.
        """
        session = self._seed_session(tmp_path, sess_id="sess-bg-absent")
        assert session.worktree_path is not None
        worktree = session.worktree_path
        self._write_context(worktree, session_id=session.id)
        hook_stdin = json.dumps(
            {
                "session_id": "claude-uuid-absent",
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )

        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        state = load_state()
        updated = next(s for s in state.sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        assert updated.claude_session_id == "claude-uuid-absent"

        events = read_events(
            consumer="test-bg-absent",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert any(
            e.payload.get("session_id") == session.id
            and e.payload.get("ticket_id") == self.SEED_TICKET_ID
            for e in events
        )

    def test_signal_stop_ignores_non_list_background_tasks(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A malformed background_tasks (non-list) is treated as no pending work.

        Mirrors the defensive-payload pattern used by test_cwd_not_string_is_noop
        and test_context_not_dict_is_noop.
        """
        session = self._seed_session(tmp_path, sess_id="sess-bg-bad")
        assert session.worktree_path is not None
        worktree = session.worktree_path
        self._write_context(worktree, session_id=session.id)
        hook_stdin = json.dumps(
            {
                "session_id": "claude-uuid-bad",
                "cwd": str(worktree),
                "hook_event_name": "Stop",
                "background_tasks": "not-a-list",
            }
        )

        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        state = load_state()
        updated = next(s for s in state.sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED

        events = read_events(
            consumer="test-bg-bad",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert any(e.payload.get("session_id") == session.id for e in events)

    # ------------------------------------------------------------------
    # Stop hook identity and lifecycle checks.
    # ------------------------------------------------------------------

    def test_signal_stop_mismatched_surface_stays_active(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A stale hook leaves active worker state untouched."""
        from cw.native_daemon import FakeNativeDaemonClient

        session = self._seed_session(tmp_path, sess_id="sess-user-active")
        state = load_state()
        target = next(s for s in state.sessions if s.id == session.id)
        target.status = SessionStatus.ACTIVE
        target.surface_ref = "tmux-pane-9"
        save_state(state)
        assert session.worktree_path is not None
        worktree = session.worktree_path
        self._write_context(worktree, session_id=session.id)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": "claude-uuid-user",
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.ACTIVE
        assert updated.claude_session_id is None
        assert updated.completed_at is None
        assert updated.completed_reason is None

        events = read_events(
            consumer="test-user-active",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert not any(e.payload.get("session_id") == session.id for e in events)

        assert daemon.stop_calls == []

    def test_signal_stop_worker_idle_is_noop(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Worker + IDLE: widened idempotency guard catches re-fires."""
        from cw.native_daemon import FakeNativeDaemonClient

        session = self._seed_session(tmp_path, sess_id="sess-user-idle")
        state = load_state()
        target = next(s for s in state.sessions if s.id == session.id)
        target.status = SessionStatus.IDLE
        save_state(state)
        assert session.worktree_path is not None
        worktree = session.worktree_path
        self._write_context(worktree, session_id=session.id)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        pre_state = load_state()
        pre_target = next(s for s in pre_state.sessions if s.id == session.id)
        pre_snapshot = pre_target.model_dump()

        hook_stdin = json.dumps(
            {
                "session_id": "claude-uuid-idle-refire",
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        post_target = next(s for s in load_state().sessions if s.id == session.id)
        assert post_target.model_dump() == pre_snapshot

        events = read_events(
            consumer="test-user-idle-refire",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert not any(e.payload.get("session_id") == session.id for e in events)

        assert daemon.stop_calls == []

    def test_signal_stop_backgrounded_worker_completes(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A legacy backgrounded worker completes on Stop."""
        from cw.native_daemon import FakeNativeDaemonClient

        session = self._seed_session(tmp_path, sess_id="sess-user-bgrd")
        state = load_state()
        target = next(s for s in state.sessions if s.id == session.id)
        target.status = SessionStatus.BACKGROUNDED
        save_state(state)
        assert session.worktree_path is not None
        worktree = session.worktree_path
        self._write_context(worktree, session_id=session.id)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": "claude-uuid-bgrd",
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        post_target = next(s for s in load_state().sessions if s.id == session.id)
        assert post_target.status == SessionStatus.COMPLETED

        events = read_events(
            consumer="test-user-bgrd",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert any(e.payload.get("session_id") == session.id for e in events)

        assert daemon.stop_calls == []

    def test_signal_stop_daemon_origin_unchanged(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Regression guard: DAEMON-origin still completes + emits + stops."""
        from cw.native_daemon import FakeNativeDaemonClient

        session = self._seed_session(tmp_path, sess_id="sess-daemon-regress")
        state = load_state()
        target = next(s for s in state.sessions if s.id == session.id)
        target.status = SessionStatus.ACTIVE
        save_state(state)
        assert session.worktree_path is not None
        worktree = session.worktree_path

        daemon = FakeNativeDaemonClient()
        short_id = daemon.spawn_bg(cwd=worktree, prompt="seed")
        state = load_state()
        target = next(s for s in state.sessions if s.id == session.id)
        target.surface_ref = short_id
        save_state(state)
        self._write_context(worktree, session_id=session.id)

        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": f"{short_id}-daemon-full-uuid",
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        runner = CliRunner()
        result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        assert updated.claude_session_id == f"{short_id}-daemon-full-uuid"

        events = read_events(
            consumer="test-daemon-regress",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert any(e.payload.get("session_id") == session.id for e in events)

        assert daemon.stop_calls == [short_id]

    def test_signal_stop_nonheadless_daemon_with_foreign_running_row_completes(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A ``headless: false`` DAEMON session with no sentinel completes (#2031).

        This is the post-fix shape of an ``/address-review`` session: it emits no
        AUTO_DEV_RESULT and owns no dev-queue row (a *different* session owns the
        ticket's RUNNING row). It must reach COMPLETED at the first Stop, stop its
        daemon worker, leave the foreign row alone, and stop pinning its worktree
        in ``cw worktree gc``'s live set.
        """
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient
        from cw.worktree import live_session_worktree_paths

        session = self._seed_session(tmp_path, sess_id="sess-nonheadless-2031")
        assert session.worktree_path is not None
        worktree = session.worktree_path

        daemon = FakeNativeDaemonClient()
        short_id = daemon.spawn_bg(cwd=worktree, prompt="seed")
        state = load_state()
        target = next(s for s in state.sessions if s.id == session.id)
        target.surface_ref = short_id
        save_state(state)
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        # Production writes an explicit ``"headless": false`` (spawn.py), not an
        # omitted key; the override wins over the helper's ``True`` default.
        self._write_headless_context(
            worktree, session_id=session.id, extra={"headless": False}
        )

        # A different session owns the ticket's RUNNING row. Leave its
        # worktree_path unset so the GC assertions isolate the session half.
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id=self.SEED_TICKET_ID,
                        client="test-client",
                        status=QueueItemStatus.RUNNING,
                        session_id="some-other-session",
                    )
                ]
            )
        )

        # The ACTIVE session pins the worktree against `cw worktree gc`.
        assert worktree in (live_session_worktree_paths() or frozenset())

        hook_stdin = json.dumps(
            {
                "session_id": f"{short_id}-nonheadless-full-uuid",
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        result = CliRunner().invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED

        events = read_events(
            consumer="test-nonheadless-2031",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert any(e.payload.get("session_id") == session.id for e in events)
        assert daemon.stop_calls == [short_id]

        # The foreign row is untouched.
        row = next(
            t for t in load_dev_queue().tasks if t.ticket_id == self.SEED_TICKET_ID
        )
        assert row.status == QueueItemStatus.RUNNING
        assert row.session_id == "some-other-session"

        # Only the session half of `cw worktree gc`'s SKIP_LIVE guard is covered
        # here; its PR-state and clean-tree conditions are out of scope.
        live_after = live_session_worktree_paths()
        assert live_after is not None
        assert worktree not in live_after

    # ------------------------------------------------------------------
    # Issue #176 Layer 1: headless-session backstop tests
    # ------------------------------------------------------------------

    def _write_headless_context(
        self,
        worktree: Path,
        *,
        session_id: str,
        ticket_id: str | None = SEED_TICKET_ID,
        extra: dict[str, object] | None = None,
    ) -> None:
        """Write a cw-context.json with ``headless: true`` (dispatch-spawned).

        *extra* merges additional top-level keys into the written object --
        ``park_comment_marker`` (#2135) and its malformed variants, which the
        Stop hook reads straight out of this same file.
        """
        claude_dir = worktree / ".claude"
        claude_dir.mkdir(parents=True, exist_ok=True)
        context: dict[str, object] = {
            "session_id": session_id,
            "session_name": "test-client/auto-dev/137",
            "client": "test-client",
            "purpose": "impl",
            "ticket_id": ticket_id,
            "headless": True,
        }
        if extra:
            context.update(extra)
        (claude_dir / "cw-context.json").write_text(json.dumps(context))

    def test_signal_stop_no_sentinel_defers_even_long_past_former_budget(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Headless session with no sentinel → defer, no matter how old.

        Inverted regression test for the process-kill-timeout removal: this
        exact fixture (61 minutes elapsed, past the old 60-minute budget)
        used to drive the session to TIMED_OUT, revert its task to PENDING,
        and stop the daemon worker. Now a sentinel-less Stop hook defers
        unconditionally — session and task are left completely untouched and
        the daemon worker is left running.
        """
        import datetime as dt

        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        # 61 minutes elapsed — past the removed 60-minute global budget.
        started_at = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        hook_time = dt.datetime(2026, 1, 1, 1, 1, 0, tzinfo=UTC)

        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        worktree = tmp_path / "worktree-timed-out"
        worktree.mkdir(parents=True, exist_ok=True)

        session = Session(
            id="sess-timed-out",
            name="test-client/auto-dev/137",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            workspace_path=workspace,
            worktree_path=worktree,
            status=SessionStatus.ACTIVE,
            started_at=started_at,
        )
        state = load_state()
        state.sessions.append(session)
        save_state(state)

        # Seed a RUNNING TicketTask so we can verify it is NOT reverted.
        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session.id,
                )
            ]
        )
        save_dev_queue(dev_store)

        self._write_headless_context(worktree, session_id=session.id)

        daemon = FakeNativeDaemonClient()
        short_id = daemon.spawn_bg(cwd=worktree, prompt="seed")
        state = load_state()
        target = next(s for s in state.sessions if s.id == session.id)
        target.surface_ref = short_id
        save_state(state)
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": f"{short_id}-timed-out-full-uuid",
                "cwd": str(worktree),
                "hook_event_name": "Stop",
                "last_assistant_message": "Waiting for review agents to complete...",
            }
        )
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        # Session left completely untouched — still ACTIVE, no TIMED_OUT.
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.ACTIVE

        # No SESSION_TIMED_OUT and no SESSION_COMPLETED for this session.
        for event_type in (
            OrchestratorEventType.SESSION_TIMED_OUT,
            OrchestratorEventType.SESSION_COMPLETED,
        ):
            events = read_events(
                consumer=f"test-no-kill-{event_type}",
                event_types=[event_type],
            )
            assert not any(e.payload.get("session_id") == session.id for e in events)

        # TicketTask left untouched — still RUNNING, session_id intact.
        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        assert task.status == QueueItemStatus.RUNNING
        assert task.session_id == session.id

        # The daemon worker is NOT stopped.
        assert daemon.stop_calls == []

    def test_signal_stop_completes_normally_with_sentinel(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Headless session with sentinel present → COMPLETED as normal.

        Verifies that the backstop does not interfere with successful runs:
        when the sentinel block is present in the transcript, the session
        should complete normally even if the budget has elapsed.
        See GitHub issue #176 Layer 1.
        """
        import datetime as dt

        from cw.native_daemon import FakeNativeDaemonClient

        started_at = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        hook_time = dt.datetime(2026, 1, 1, 0, 31, 0, tzinfo=UTC)

        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        worktree = tmp_path / "worktree-sentinel"
        worktree.mkdir(parents=True, exist_ok=True)

        session = Session(
            id="sess-sentinel",
            name="test-client/auto-dev/137",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            workspace_path=workspace,
            worktree_path=worktree,
            status=SessionStatus.ACTIVE,
            started_at=started_at,
        )
        state = load_state()
        state.sessions.append(session)
        save_state(state)
        self._write_headless_context(worktree, session_id=session.id, ticket_id="215")

        # Write a real Claude-shaped transcript JSONL with an assistant
        # record carrying a parseable sentinel block. The parser walks the
        # same shape signal_stop sees in production (issue #176 Layer 1).
        claude_session_id = "abc12345"
        fake_home = tmp_path / "fake-home"
        encoded = str(worktree).replace("/", "-").replace(".", "-")
        transcript_dir = fake_home / ".claude" / "projects" / encoded
        transcript_dir.mkdir(parents=True, exist_ok=True)
        # Use the preserved #215 fixture — it parses to a valid AutoDevResult
        # with status=plan_pending_approval and exercises every cross-field
        # invariant in auto_dev_result.py.
        record = {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": _SENTINEL_215_PLAN_PENDING}],
            },
        }
        (transcript_dir / f"{claude_session_id}.jsonl").write_text(
            json.dumps(record) + "\n"
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED

        timed_out_events = read_events(
            consumer="test-sentinel-no-timeout",
            event_types=[OrchestratorEventType.SESSION_TIMED_OUT],
        )
        assert not any(
            e.payload.get("session_id") == session.id for e in timed_out_events
        )

    def test_signal_stop_populates_last_result_on_sentinel(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Headless session with a parseable sentinel → session.last_result set.

        Regression for GitHub issue #225: signal_stop previously called
        the bool sentinel-check helper and threw the parse away. Headless
        DAEMON sessions completed with last_result=None even when the
        agent emitted a valid AUTO_DEV_RESULT block. The orchestrator's
        consume_completed_sessions then had nothing to route on.
        """
        import datetime as dt

        from cw.native_daemon import FakeNativeDaemonClient

        started_at = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        hook_time = dt.datetime(2026, 1, 1, 0, 31, 0, tzinfo=UTC)

        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        worktree = tmp_path / "worktree-225"
        worktree.mkdir(parents=True, exist_ok=True)

        session = Session(
            id="sess-225",
            name="test-client/auto-dev/214",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            workspace_path=workspace,
            worktree_path=worktree,
            status=SessionStatus.ACTIVE,
            started_at=started_at,
        )
        state = load_state()
        state.sessions.append(session)
        save_state(state)
        self._write_headless_context(worktree, session_id=session.id, ticket_id="214")

        # Write a real transcript with the preserved #214 sentinel — the
        # exact failure mode that motivated #225.
        claude_session_id = "uuid-225"
        fake_home = tmp_path / "fake-home"
        encoded = str(worktree).replace("/", "-").replace(".", "-")
        project_dir = fake_home / ".claude" / "projects" / encoded
        project_dir.mkdir(parents=True, exist_ok=True)
        record = {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": _SENTINEL_214_BLOCKED}],
            },
        }
        (project_dir / f"{claude_session_id}.jsonl").write_text(
            json.dumps(record) + "\n"
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        assert updated.last_result is not None
        assert updated.last_result["status"] == "blocked"
        assert updated.last_result["ticket_id"] == "214"
        assert updated.last_result["stage_reached"] == "stage1_plan"
        assert updated.last_result_source == LastResultSource.STOP_HOOK_HARVEST

    def _run_scope_guard_signal_stop(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        worktree: Path,
        *,
        session_id: str,
    ) -> Session:
        """Drive signal-stop over an inflated sentinel; return the reloaded session."""
        import datetime as dt

        from cw.native_daemon import FakeNativeDaemonClient

        started_at = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        hook_time = dt.datetime(2026, 1, 1, 0, 31, 0, tzinfo=UTC)
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)

        session = Session(
            id=session_id,
            name="test-client/auto-dev/1487",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            workspace_path=workspace,
            worktree_path=worktree,
            status=SessionStatus.ACTIVE,
            started_at=started_at,
        )
        state = load_state()
        state.sessions.append(session)
        save_state(state)

        payload = _inflate_scope(_valid_payload())
        self._write_headless_context(
            worktree,
            session_id=session.id,
            ticket_id=str(payload["ticket_id"]),
        )
        frame = "<<<AUTO_DEV_RESULT\n" + json.dumps(payload) + "\nAUTO_DEV_RESULT>>>"
        claude_session_id = "uuid-1487"
        fake_home = tmp_path / "fake-home"
        encoded = str(worktree).replace("/", "-").replace(".", "-")
        project_dir = fake_home / ".claude" / "projects" / encoded
        project_dir.mkdir(parents=True, exist_ok=True)
        record = {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": frame}],
            },
        }
        (project_dir / f"{claude_session_id}.jsonl").write_text(
            json.dumps(record) + "\n"
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output
        return next(s for s in load_state().sessions if s.id == session_id)

    def test_signal_stop_corrects_inflated_scope_against_git_facts(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        make_git_repo: Callable[..., Path],
    ) -> None:
        """#1487: the Stop-hook parse verifies scope before writing last_result.

        No clients.yaml on disk, so the client is unresolvable and the guard
        falls back to measuring against ``main`` — the correction still lands.
        """
        worktree = _make_stale_base_repo(make_git_repo, "wt-hook-scope")
        updated = self._run_scope_guard_signal_stop(
            tmp_path, monkeypatch, worktree, session_id="sess-1487"
        )

        assert updated.last_result is not None
        assert updated.last_result["scope"]["files"] == SCOPE_GUARD_FILES
        assert updated.last_result["scope"]["lines_actual"] == SCOPE_GUARD_LINES
        assert updated.last_result_source == LastResultSource.STOP_HOOK_HARVEST

    def test_signal_stop_scope_guard_uses_client_default_branch(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        make_git_repo: Callable[..., Path],
    ) -> None:
        """#1487: a configured client's default_branch drives the measurement."""
        worktree = _make_stale_base_repo(
            make_git_repo, "wt-hook-trunk", default_branch="trunk"
        )
        write_clients_yaml(
            ClientSpec("test-client", "/tmp/ws-test", default_branch="trunk")
        )

        updated = self._run_scope_guard_signal_stop(
            tmp_path, monkeypatch, worktree, session_id="sess-1487-trunk"
        )

        assert updated.last_result is not None
        assert updated.last_result["scope"]["files"] == SCOPE_GUARD_FILES
        assert updated.last_result["scope"]["lines_actual"] == SCOPE_GUARD_LINES

    def test_signal_stop_scope_guard_survives_malformed_clients_yaml(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        make_git_repo: Callable[..., Path],
    ) -> None:
        """#1487 fix loop: a real YAML syntax error must not crash signal-stop.

        Regression pin: before the fix, _verify_headless_scope caught only
        CwError around get_client(), which does not cover yaml.YAMLError —
        a malformed clients.yaml crashed the Stop hook outright.
        """
        worktree = _make_stale_base_repo(make_git_repo, "wt-hook-badyaml")
        config_dir = tmp_config_dir / ".config" / "cw"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "clients.yaml").write_text("clients: [\n  unterminated\n")

        updated = self._run_scope_guard_signal_stop(
            tmp_path, monkeypatch, worktree, session_id="sess-1487-badyaml"
        )

        assert updated.last_result is not None
        assert updated.last_result["scope"]["files"] == SCOPE_GUARD_FILES
        assert updated.last_result["scope"]["lines_actual"] == SCOPE_GUARD_LINES
        assert updated.last_result_source == LastResultSource.STOP_HOOK_HARVEST

    def test_signal_stop_defers_under_budget_no_sentinel(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Headless session under budget with no sentinel → defer (no transition).

        The session remains ACTIVE; no event is emitted. Another Stop hook
        will fire later, or reconcile will catch it.
        See GitHub issue #176 Layer 1.
        """
        import datetime as dt

        from cw.native_daemon import FakeNativeDaemonClient

        # Session is 5 minutes old — well under the 30-minute budget.
        started_at = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        hook_time = dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)

        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        worktree = tmp_path / "worktree-under-budget"
        worktree.mkdir(parents=True, exist_ok=True)

        session = Session(
            id="sess-under-budget",
            name="test-client/auto-dev/137",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            workspace_path=workspace,
            worktree_path=worktree,
            status=SessionStatus.ACTIVE,
            started_at=started_at,
        )
        state = load_state()
        state.sessions.append(session)
        save_state(state)
        self._write_headless_context(worktree, session_id=session.id)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": "claude-uuid-under-budget",
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        # Session must not have changed status.
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.ACTIVE

        # No events of either kind.
        for event_type in (
            OrchestratorEventType.SESSION_COMPLETED,
            OrchestratorEventType.SESSION_TIMED_OUT,
        ):
            events = read_events(
                consumer=f"test-under-budget-{event_type}",
                event_types=[event_type],
            )
            assert not any(e.payload.get("session_id") == session.id for e in events)

        # daemon.stop must NOT have been called.
        assert daemon.stop_calls == []

    def _setup_headless_session(
        self,
        tmp_path: Path,
        session_id: str,
        worktree_name: str,
        surface_ref: str | None = None,
    ) -> tuple[Path, Session]:
        """Seed state with a DAEMON ACTIVE session and return (worktree, session)."""
        import datetime as dt

        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        worktree = tmp_path / worktree_name
        worktree.mkdir(parents=True, exist_ok=True)

        session = Session(
            id=session_id,
            name="test-client/auto-dev/137",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            workspace_path=workspace,
            worktree_path=worktree,
            status=SessionStatus.ACTIVE,
            started_at=dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
            surface_ref=surface_ref,
        )
        state = load_state()
        state.sessions.append(session)
        save_state(state)
        return worktree, session

    def test_signal_stop_no_op_marks_task_completed_directly(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """no_op sentinel → task COMPLETED before session COMPLETED.

        Regression for GitHub issue #251 Bug A: _apply_sentinel_to_task
        must set the task to COMPLETED *before* save_state marks the
        session COMPLETED, closing the race with revert_completed_silent_tasks.
        """
        import datetime as dt

        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path, "sess-251-no-op", "worktree-251-no-op"
        )
        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session.id,
                    attempts=1,
                )
            ]
        )
        save_dev_queue(dev_store)
        self._write_headless_context(worktree, session_id=session.id)

        claude_session_id = "uuid-251-no-op"
        fake_home = tmp_path / "fake-home-no-op"
        _write_stop_hook_transcript(
            fake_home, worktree, claude_session_id, _SENTINEL_251_NO_OP
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        hook_time = dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED

        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        assert task.status == QueueItemStatus.COMPLETED

    def test_signal_stop_prefers_emitted_result_over_transcript(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#536: a prior ``cw result emit`` wins over the transcript re-parse.

        When the session already carries a terminal ``last_result`` (an emitted
        AutoDevResult), the Stop hook must NOT re-parse the transcript nor
        overwrite the emit-time value. A transcript with a *different* status
        (``no_op``) is deliberately present so the test can actually
        distinguish "overwrite correctly skipped" from "overwrite guard
        silently broken" -- if the guard regressed, the transcript's no_op
        would win and the assertions below would fail. The session still
        completes and routes its RUNNING task from the emitted result (inline
        #251 routing intact).
        """
        import datetime as dt

        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path, "sess-536-emit", "worktree-536-emit"
        )
        # Simulate a prior `cw result emit`: a terminal shipped result is
        # already persisted on the session before the Stop hook fires.
        state = load_state()
        target = next(s for s in state.sessions if s.id == session.id)
        target.last_result = _valid_payload()
        target.last_result_source = LastResultSource.EMIT_CLI
        save_state(state)

        # B2: apply_staged_decision needs the pipeline to route shipped →
        # COMPLETED. Place the task at the terminal stage (mirrors the #285
        # shipped-routing test above).
        write_clients_yaml(staged_client("test-client", "/tmp/ws-test"))
        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session.id,
                    attempts=1,
                    stage=Stage.FINALIZE,
                )
            ]
        )
        save_dev_queue(dev_store)
        self._write_headless_context(worktree, session_id=session.id)

        # A transcript IS written, with a status ("no_op") that differs from
        # the emitted last_result ("shipped"). The emit-precedence gate must
        # short-circuit the transcript parse entirely and reconstruct from
        # last_result -- if it didn't, the assertions below would observe the
        # transcript's no_op outcome instead.
        claude_session_id = "uuid-536-emit"
        fake_home = tmp_path / "fake-home-536-emit"
        _write_stop_hook_transcript(
            fake_home, worktree, claude_session_id, _SENTINEL_251_NO_OP
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        hook_time = dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        # Emit-time value preserved — NOT overwritten by the transcript's no_op.
        assert updated.last_result is not None
        assert updated.last_result["status"] == "shipped"
        # Door is never called on the emit_terminal branch — source stays
        # the original emitter's, no flip to STOP_HOOK_HARVEST.
        assert updated.last_result_source == LastResultSource.EMIT_CLI

        # Stop remains the completion-event source.
        events = read_events(
            consumer="test-536-emit",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert any(e.payload.get("session_id") == session.id for e in events)

        # Inline #251 routing fired from the emit-time (shipped) value, not the
        # transcript's no_op -- mirroring the sibling assertion in
        # test_signal_stop_no_op_marks_task_completed_directly (same
        # client/ticket_id, same stage5_post_create terminal stage).
        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        assert task.status == QueueItemStatus.COMPLETED

    def test_signal_stop_falls_back_to_transcript_on_malformed_emitted_result(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#536: a malformed emitted ``last_result`` doesn't crash the hook.

        ``_has_terminal_sentinel`` only checks for a "status" key -- it does
        not guarantee the dict validates as ``AutoDevResult``. If some other
        writer ever leaves a "status"-keyed dict that isn't a full
        AutoDevResult, the Stop hook must not raise ``ValidationError`` out of
        the hook (which must never block claude from exiting): it re-parses
        the transcript for task routing purposes, but the freshly re-parsed
        transcript sentinel (#1457) is now written through the
        ``emit_result_locked`` door, which arbitrates first-writer-wins on
        ``has_terminal_result`` (key presence only, RFC 0012 S2). The
        malformed ``{"status": "blocked"}`` value already counts as
        terminal, so the door refuses the harvest write and the malformed
        value is left in place untouched -- task routing is unaffected since
        it runs off the in-memory re-parsed ``no_op`` object before the door
        is ever called.
        """
        import datetime as dt

        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path, "sess-536-malformed", "worktree-536-malformed"
        )
        # A "status"-keyed dict that does NOT validate as AutoDevResult
        # (missing every other required field) -- _has_terminal_sentinel
        # still reports this as terminal.
        state = load_state()
        target = next(s for s in state.sessions if s.id == session.id)
        target.last_result = {"status": "blocked"}
        save_state(state)

        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session.id,
                    attempts=1,
                )
            ]
        )
        save_dev_queue(dev_store)
        self._write_headless_context(worktree, session_id=session.id)

        claude_session_id = "uuid-536-malformed"
        fake_home = tmp_path / "fake-home-536-malformed"
        _write_stop_hook_transcript(
            fake_home, worktree, claude_session_id, _SENTINEL_251_NO_OP
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        hook_time = dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        # Door refuses the harvest write (has_terminal_result is key-presence
        # only) -- the malformed value is left in place, not overwritten by
        # the transcript's freshly-parsed no_op.
        assert updated.last_result == {"status": "blocked"}
        assert updated.last_result_source is None

        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        assert task.status == QueueItemStatus.COMPLETED

    def test_signal_stop_premises_pending_v2_marks_task_blocked_on_user(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """premises_pending_verification at schema_version=2 → BLOCKED_ON_USER.

        Regression for GitHub issue #316: schema_version<4 gate caused
        validation_failed BlockedResult → retry loop. After fix, parses
        as AutoDevResult → BLOCKED_ON_USER (not COMPLETED). See #489.
        """
        import datetime as dt

        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path, "sess-316-premises", "worktree-316-premises"
        )
        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session.id,
                    attempts=1,
                )
            ]
        )
        save_dev_queue(dev_store)
        self._write_headless_context(worktree, session_id=session.id)

        claude_session_id = "uuid-316-premises"
        fake_home = tmp_path / "fake-home-316-premises"
        _write_stop_hook_transcript(
            fake_home, worktree, claude_session_id, _SENTINEL_316_PREMISES_PENDING_V2
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        hook_time = dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED

        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        assert task.status == QueueItemStatus.BLOCKED_ON_USER

    def test_signal_stop_ambiguities_pending_v2_marks_task_blocked_on_user(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """ambiguities_pending_resolution at schema_version=2 → BLOCKED_ON_USER.

        Regression for GitHub issue #316. Paused sentinels must not be
        routed to COMPLETED — they require human attention. See #489.
        """
        import datetime as dt

        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path, "sess-316-ambiguities", "worktree-316-ambiguities"
        )
        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session.id,
                    attempts=1,
                )
            ]
        )
        save_dev_queue(dev_store)
        self._write_headless_context(worktree, session_id=session.id)

        claude_session_id = "uuid-316-ambiguities"
        fake_home = tmp_path / "fake-home-316-ambiguities"
        _write_stop_hook_transcript(
            fake_home, worktree, claude_session_id, _SENTINEL_316_AMBIGUITIES_PENDING_V2
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        hook_time = dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED

        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        assert task.status == QueueItemStatus.BLOCKED_ON_USER

    def test_signal_stop_validation_failed_reverts_to_pending_under_cap(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """validation_failed sentinel with attempts < cap → task PENDING.

        Regression for GitHub issue #251 Bug B: malformed sentinel with
        reason='validation_failed' should revert to PENDING (retry) when
        the task has not yet exceeded the hard cap.
        """
        import datetime as dt

        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path, "sess-251-vf-under", "worktree-251-vf-under"
        )
        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session.id,
                    attempts=1,
                )
            ]
        )
        save_dev_queue(dev_store)
        self._write_headless_context(worktree, session_id=session.id)

        claude_session_id = "uuid-251-vf-under"
        fake_home = tmp_path / "fake-home-vf-under"
        _write_stop_hook_transcript(
            fake_home, worktree, claude_session_id, _SENTINEL_251_VALIDATION_FAILED
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        hook_time = dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        # Genuine parser-synthesized BlockedResult goes through the widened
        # door (RFC 0012 A1, #1457) and is accepted -- no prior terminal
        # result was present to trigger refusal.
        assert updated.last_result is not None
        assert updated.last_result["status"] == "blocked"
        assert updated.last_result_source == LastResultSource.STOP_HOOK_HARVEST

        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        assert task.status == QueueItemStatus.PENDING
        assert task.session_id is None

    def test_signal_stop_validation_failed_marks_failed_at_cap(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """validation_failed sentinel with attempts >= cap → task FAILED.

        Regression for GitHub issue #251 Bug B: once a task hits the hard
        cap (_VALIDATION_FAILED_MAX_ATTEMPTS=3) on validation_failed retries,
        it must be marked FAILED to stop infinite re-dispatch.
        """
        import datetime as dt

        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient
        from cw.reconcile import _VALIDATION_FAILED_MAX_ATTEMPTS

        worktree, session = self._setup_headless_session(
            tmp_path,
            "sess-251-vf-cap",
            "worktree-251-vf-cap",
            surface_ref="sfref-251-vfcap",
        )
        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session.id,
                    attempts=_VALIDATION_FAILED_MAX_ATTEMPTS,
                )
            ]
        )
        save_dev_queue(dev_store)
        self._write_headless_context(worktree, session_id=session.id)

        # Prefix must match surface_ref="sfref-251-vfcap" (stale-hook guard,
        # sessions.py ~:731-737) or the hook is dropped before it's parsed.
        claude_session_id = "sfref-251-vfcap-uuid"
        fake_home = tmp_path / "fake-home-vf-cap"
        _write_stop_hook_transcript(
            fake_home, worktree, claude_session_id, _SENTINEL_251_VALIDATION_FAILED
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        hook_time = dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        assert task.status == QueueItemStatus.FAILED

        # GitHub #1189: this FAILED-landing branch must also report
        # routed=False on the session side so signal_stop does not complete a
        # session whose task it just landed terminal-FAILED.
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status != SessionStatus.COMPLETED
        # routed=False bails before the door is ever called (#1457) -- nothing
        # is written to last_result.
        assert updated.last_result is None
        assert daemon.stop_calls == ["sfref-251-vfcap"]

    def test_signal_stop_blocked_retry_eligible_routes_blocked_on_user(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """blocked + retry_eligible=True → task BLOCKED_ON_USER (B2 Rule 5).

        Pre-B2 the monolith routing used retry_eligible to decide PENDING vs
        COMPLETED; B2 unifies the routing table and treats blocked as a
        STAGE_FAILURE → BLOCKED_ON_USER regardless of retry_eligible (#698).
        The operator (or the orchestrate lane) decides whether to re-dispatch.
        """
        import datetime as dt

        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path, "sess-251-blocked-retry", "worktree-251-blocked-retry"
        )
        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session.id,
                    attempts=1,
                )
            ]
        )
        save_dev_queue(dev_store)
        self._write_headless_context(worktree, session_id=session.id)

        claude_session_id = "uuid-251-blocked-retry"
        fake_home = tmp_path / "fake-home-blocked-retry"
        _write_stop_hook_transcript(
            fake_home, worktree, claude_session_id, _SENTINEL_251_BLOCKED_RETRY
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        hook_time = dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        # B2: blocked → STAGE_FAILURE (Rule 5) → BLOCKED_ON_USER, not PENDING
        assert task.status == QueueItemStatus.BLOCKED_ON_USER

    def test_signal_stop_blocked_not_retry_eligible_routes_blocked_on_user(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """blocked sentinel with retry_eligible=False → BLOCKED_ON_USER (B2 Rule 5).

        Pre-B2 the monolith routing mapped retry_eligible=False to COMPLETED.
        B2 unifies the routing table: blocked is a STAGE_FAILURE (Rule 5) →
        BLOCKED_ON_USER regardless of retry_eligible (#698). The operator
        decides what to do with a non-retryable blocker.
        """
        import datetime as dt

        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path, "sess-251-blocked-no-retry", "worktree-251-blocked-no-retry"
        )
        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session.id,
                    attempts=1,
                )
            ]
        )
        save_dev_queue(dev_store)
        self._write_headless_context(worktree, session_id=session.id)

        claude_session_id = "uuid-251-blocked-no-retry"
        fake_home = tmp_path / "fake-home-blocked-no-retry"
        _write_stop_hook_transcript(
            fake_home, worktree, claude_session_id, _SENTINEL_251_BLOCKED_NO_RETRY
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        hook_time = dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        # B2: blocked → STAGE_FAILURE (Rule 5) → BLOCKED_ON_USER, not COMPLETED
        assert task.status == QueueItemStatus.BLOCKED_ON_USER

    def test_signal_stop_stale_hook_guard_drops_mismatched_session(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Stale stop hook whose claude_session_id doesn't match surface_ref is dropped.

        Regression for GitHub issue #285. When dispatch rewrites cw-context.json
        with session2's ID for a retry, a Stop hook fired by session1's still-live
        Claude process carries session1's Claude UUID in its payload but reads
        session2's CW session ID from context. The stale-hook guard must detect
        the mismatch (payload UUID doesn't start with session2's surface_ref) and
        return without modifying the task or session2's status.
        """
        import datetime as dt

        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        # Session2 is the current (retry) attempt; surface_ref="next0002".
        worktree, session2 = self._setup_headless_session(
            tmp_path, "sess-285-guard-s2", "worktree-285-guard"
        )
        state = load_state()
        s2 = next(s for s in state.sessions if s.id == session2.id)
        s2.surface_ref = "next0002"
        save_state(state)

        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session2.id,
                    attempts=2,
                )
            ]
        )
        save_dev_queue(dev_store)
        # cw-context.json points to session2 (dispatch overwrote it for retry).
        self._write_headless_context(worktree, session_id=session2.id)

        # Stale hook from session1: UUID starts with "prev0001", not "next0002".
        stale_claude_id = "prev0001-old-session1-uuid"
        fake_home = tmp_path / "fake-home-285-guard"
        _write_stop_hook_transcript(
            fake_home, worktree, stale_claude_id, _SENTINEL_251_BLOCKED_RETRY
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": stale_claude_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        hook_time = dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        # Stale hook dropped — task still RUNNING for session2.
        task = next(
            t for t in load_dev_queue().tasks if t.ticket_id == self.SEED_TICKET_ID
        )
        assert task.status == QueueItemStatus.RUNNING
        assert task.session_id == session2.id

        # Session2 still ACTIVE — stale hook must not have completed it.
        s2_after = next(s for s in load_state().sessions if s.id == session2.id)
        assert s2_after.status == SessionStatus.ACTIVE

    def _seed_seq_session(
        self,
        *,
        session_id: str,
        surface_ref: str,
        started_at: datetime,
        workspace: Path,
        worktree: Path,
    ) -> Session:
        """Append a DAEMON ACTIVE session on a shared worktree to state and persist."""
        session = Session(
            id=session_id,
            name="test-client/auto-dev/137",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            workspace_path=workspace,
            worktree_path=worktree,
            status=SessionStatus.ACTIVE,
            surface_ref=surface_ref,
            started_at=started_at,
        )
        state = load_state()
        state.sessions.append(session)
        save_state(state)
        return session

    def _invoke_signal_stop(
        self,
        runner: CliRunner,
        *,
        claude_id: str,
        worktree: Path,
        frozen_at: datetime,
    ) -> Result:
        """Invoke ``cw signal-stop`` with a Stop-hook payload at a frozen time."""
        with freeze_time(frozen_at):
            return runner.invoke(
                main,
                ["signal-stop"],
                input=json.dumps(
                    {
                        "session_id": claude_id,
                        "cwd": str(worktree),
                        "hook_event_name": "Stop",
                    }
                ),
            )

    def test_signal_stop_blocked_retry_shipped_sequence_completes_task(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """blocked→retry→shipped: task must end at COMPLETED, not PENDING.

        Regression test for GitHub issue #285 (evidence from #139). The pre-fix
        failure sequence:
          1. Attempt 1 blocks (retry_eligible). signal_stop reverts task to
             PENDING and calls native_daemon.stop(session1.surface_ref).
          2. Dispatch re-claims: task RUNNING+session2.id. spawn_create_impl
             overwrites cw-context.json with session2's CW ID.
          3. Stale stop hook fires for session1 AFTER the overwrite. Hook
             payload has session1's Claude UUID; cw-context reads session2's
             CW ID. Without the guard: blocked sentinel applies to session2's
             task → PENDING again; session2 marked COMPLETED prematurely.
          4. Session2 ships but its real stop hook sees session2.status==COMPLETED
             and returns early. Task stuck at PENDING.
        With the stale-hook guard step 3 is a no-op, and session2's shipped
        hook correctly transitions the task to COMPLETED.
        """
        import datetime as dt

        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        workspace = tmp_path / "workspace-285"
        workspace.mkdir(parents=True, exist_ok=True)
        worktree = tmp_path / "worktree-285-seq"
        worktree.mkdir(parents=True, exist_ok=True)

        # === Attempt 1: session1 runs, emits blocked+retry_eligible ===
        session1 = self._seed_seq_session(
            session_id="sess-285-seq-s1",
            surface_ref="aabb1100",
            started_at=dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
            workspace=workspace,
            worktree=worktree,
        )

        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session1.id,
                    attempts=1,
                )
            ]
        )
        save_dev_queue(dev_store)
        self._write_headless_context(worktree, session_id=session1.id)

        s1_claude_id = "aabb1100-session1-full-uuid"
        fake_home = tmp_path / "fake-home-285-seq"
        _write_stop_hook_transcript(
            fake_home, worktree, s1_claude_id, _SENTINEL_251_BLOCKED_RETRY
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        runner = CliRunner()
        r1 = self._invoke_signal_stop(
            runner,
            claude_id=s1_claude_id,
            worktree=worktree,
            frozen_at=dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC),
        )
        assert r1.exit_code == 0, r1.output

        task_after_1 = next(
            t for t in load_dev_queue().tasks if t.ticket_id == self.SEED_TICKET_ID
        )
        # B2: blocked → STAGE_FAILURE (Rule 5) → BLOCKED_ON_USER; session_id retained
        assert task_after_1.status == QueueItemStatus.BLOCKED_ON_USER

        # === Dispatch re-claims: session2 spawned, cw-context.json overwritten ===
        session2 = self._seed_seq_session(
            session_id="sess-285-seq-s2",
            surface_ref="ccdd2200",
            started_at=dt.datetime(2026, 1, 1, 0, 6, 0, tzinfo=UTC),
            workspace=workspace,
            worktree=worktree,
        )

        # B2: apply_staged_decision needs the pipeline to route shipped → COMPLETED.
        # Place task at terminal stage (FINALIZE) so shipped there → COMPLETED.
        write_clients_yaml(staged_client("test-client", "/tmp/ws-test"))
        store2 = load_dev_queue()
        task2 = next(t for t in store2.tasks if t.ticket_id == self.SEED_TICKET_ID)
        task2.status = QueueItemStatus.RUNNING
        task2.session_id = session2.id
        task2.stage = Stage.FINALIZE  # terminal; shipped here → COMPLETED
        task2.attempts = 2
        save_dev_queue(store2)

        # spawn_create_impl overwrites cw-context.json with session2's CW ID.
        self._write_headless_context(worktree, session_id=session2.id)

        # === Stale hook fires for session1 after cw-context.json overwrite ===
        # Hook payload still carries session1's Claude UUID ("aabb1100-…");
        # cw-context.json now has session2's CW ID. Guard must drop this.
        r_stale = self._invoke_signal_stop(
            runner,
            claude_id=s1_claude_id,
            worktree=worktree,
            frozen_at=dt.datetime(2026, 1, 1, 0, 6, 1, tzinfo=UTC),
        )
        assert r_stale.exit_code == 0, r_stale.output

        task_after_stale = next(
            t for t in load_dev_queue().tasks if t.ticket_id == self.SEED_TICKET_ID
        )
        assert task_after_stale.status == QueueItemStatus.RUNNING, (
            "Stale hook must not have reverted the task to PENDING"
        )
        assert task_after_stale.session_id == session2.id
        s2_mid = next(s for s in load_state().sessions if s.id == session2.id)
        assert s2_mid.status == SessionStatus.ACTIVE, (
            "Stale hook must not have completed session2 prematurely"
        )

        # === Attempt 2: session2 ships ===
        s2_claude_id = "ccdd2200-session2-full-uuid"
        _write_stop_hook_transcript(
            fake_home, worktree, s2_claude_id, _SENTINEL_285_SHIPPED
        )

        r2 = self._invoke_signal_stop(
            runner,
            claude_id=s2_claude_id,
            worktree=worktree,
            frozen_at=dt.datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC),
        )
        assert r2.exit_code == 0, r2.output

        task_final = next(
            t for t in load_dev_queue().tasks if t.ticket_id == self.SEED_TICKET_ID
        )
        assert task_final.status == QueueItemStatus.COMPLETED, (
            f"Expected COMPLETED but got {task_final.status} — "
            "regression: stale stop hook left task PENDING after blocked→retry→shipped"
        )

    def _setup_parked_rescue(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        name: str,
        stage: Stage,
        sentinel_text: str,
    ) -> tuple[Session, Path]:
        """Seed a headless session whose dev-queue task is idle-parked (#918).

        The task is BLOCKED_ON_USER retaining session_id (the recurrence shape);
        the session is ACTIVE/headless and the transcript carries *sentinel_text*.
        Returns (session, worktree) after invoking ``cw signal-stop``.
        """
        import datetime as dt

        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path, f"sess-918-{name}", f"worktree-918-{name}"
        )
        write_clients_yaml(staged_client("test-client", default_path("ws-test")))
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id=self.SEED_TICKET_ID,
                        client="test-client",
                        status=QueueItemStatus.BLOCKED_ON_USER,
                        session_id=session.id,  # retained across the park (#918)
                        stage=stage,
                        scope_hint="small",
                        attempts=1,
                    )
                ]
            )
        )
        self._write_headless_context(worktree, session_id=session.id)

        claude_session_id = f"uuid-918-{name}"
        fake_home = tmp_path / f"fake-home-918-{name}"
        _write_stop_hook_transcript(
            fake_home, worktree, claude_session_id, sentinel_text
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        runner = CliRunner()
        with freeze_time(dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)):
            result = runner.invoke(
                main,
                ["signal-stop"],
                input=json.dumps(
                    {
                        "session_id": claude_session_id,
                        "cwd": str(worktree),
                        "hook_event_name": "Stop",
                    }
                ),
            )
        assert result.exit_code == 0, result.output
        return session, worktree

    def _session_completed_payload(self, consumer: str) -> dict[str, object]:
        events = read_events(
            consumer=consumer,
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert len(events) == 1
        return events[0].payload

    def test_signal_stop_late_sentinel_rescues_parked_task(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Late stage_complete rescues an idle-parked task at a non-terminal stage.

        Regression for GitHub #918: a task parked BLOCKED_ON_USER by the idle
        watchdog (retaining session_id) must be advanced when its late Stop-hook
        sentinel arrives, and the SESSION_COMPLETED payload must flag the rescue.
        """
        from cw.dev_queue import load_dev_queue
        from cw.models import QueueItemStatus

        session, _ = self._setup_parked_rescue(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            name="nonterm",
            stage=Stage.IMPL,
            sentinel_text=_SENTINEL_918_STAGE_COMPLETE,
        )

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        task = next(
            t for t in load_dev_queue().tasks if t.ticket_id == self.SEED_TICKET_ID
        )
        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.REVIEW

        payload = self._session_completed_payload("test-918-nonterm")
        assert payload["rescued"] is True
        assert payload["rescue_reason"] == "late_sentinel"

    def test_signal_stop_late_sentinel_rescues_parked_task_terminal(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Late shipped rescues an idle-parked task at the terminal stage (#918)."""
        from cw.dev_queue import load_dev_queue
        from cw.models import QueueItemStatus

        session, _ = self._setup_parked_rescue(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            name="term",
            stage=Stage.FINALIZE,
            sentinel_text=_SENTINEL_285_SHIPPED,
        )

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        task = next(
            t for t in load_dev_queue().tasks if t.ticket_id == self.SEED_TICKET_ID
        )
        assert task.status == QueueItemStatus.COMPLETED
        assert task.pr_url == "https://github.com/foo/bar/pull/285"

        payload = self._session_completed_payload("test-918-term")
        assert payload["rescued"] is True

    def test_signal_stop_late_no_op_rescues_parked_task(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Late no_op rescues an idle-parked task → COMPLETED (#918)."""
        from cw.dev_queue import load_dev_queue
        from cw.models import QueueItemStatus

        session, _ = self._setup_parked_rescue(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            name="noop",
            stage=Stage.PLAN,
            sentinel_text=_SENTINEL_251_NO_OP,
        )

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        task = next(
            t for t in load_dev_queue().tasks if t.ticket_id == self.SEED_TICKET_ID
        )
        assert task.status == QueueItemStatus.COMPLETED
        assert task.disposition == "no_op"

        payload = self._session_completed_payload("test-918-noop")
        assert payload["rescued"] is True

    def test_signal_stop_late_blocked_autodev_reparks(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Late AutoDevResult(blocked) re-parks the task; rescue flagged (#918)."""
        from cw.dev_queue import load_dev_queue
        from cw.models import QueueItemStatus

        session, _ = self._setup_parked_rescue(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            name="blk",
            stage=Stage.IMPL,
            sentinel_text=_SENTINEL_918_IMPL_BLOCKED_NO_RETRY,
        )

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        task = next(
            t for t in load_dev_queue().tasks if t.ticket_id == self.SEED_TICKET_ID
        )
        assert task.status == QueueItemStatus.BLOCKED_ON_USER

        payload = self._session_completed_payload("test-918-blk")
        assert payload["rescued"] is True

    def test_signal_stop_late_blocked_result_no_rescue(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Late BlockedResult leaves parked task untouched; no rescue keys (#918)."""
        from cw.dev_queue import load_dev_queue
        from cw.models import QueueItemStatus

        session, _ = self._setup_parked_rescue(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            name="blkres",
            stage=Stage.IMPL,
            sentinel_text=_SENTINEL_918_MALFORMED,
        )

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        task = next(
            t for t in load_dev_queue().tasks if t.ticket_id == self.SEED_TICKET_ID
        )
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition is None

        payload = self._session_completed_payload("test-918-blkres")
        assert "rescued" not in payload
        assert "rescue_reason" not in payload

    def test_signal_stop_stage_mismatch_does_not_orphan_task_or_complete_session(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """GitHub #1031: a stale/replayed stage_complete sentinel must not
        complete the session or leave the task orphaned (mirrors phantom's
        #1019 stage-mismatch guard, extended to the Stop-hook path).

        The task's row has already advanced to REVIEW by the time this stale
        IMPL-leg (stage_reached=stage2_impl) sentinel is discovered -- the
        #986 shape. ``_apply_sentinel_to_task`` reports ``routed=False`` for
        the mismatch; signal_stop must leave session and task exactly as they
        were -- no COMPLETED transition, no SESSION_COMPLETED event, no
        daemon stop call.
        """
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path,
            "sess-1031-mismatch",
            "worktree-1031-mismatch",
            surface_ref="sfref-1031-mismatch",
        )
        write_clients_yaml(staged_client("test-client", "/tmp/ws-test"))
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id=self.SEED_TICKET_ID,
                        client="test-client",
                        status=QueueItemStatus.RUNNING,
                        session_id=session.id,
                        # Row already advanced past IMPL by the time this
                        # stale IMPL-leg sentinel is discovered (#986 shape).
                        stage=Stage.REVIEW,
                        attempts=1,
                    )
                ]
            )
        )
        self._write_headless_context(worktree, session_id=session.id)

        # Prefix must match surface_ref="sfref-1031-mismatch" (stale-hook
        # guard, sessions.py ~:731-737) or the hook is dropped before it's
        # parsed -- a non-None surface_ref is required (#1273) so this
        # regression test actually exercises the landed_terminal=False path
        # instead of trivially passing via the surface_ref-gated daemon-stop
        # guard short-circuiting on surface_ref=None.
        claude_session_id = "sfref-1031-mismatch-uuid"
        fake_home = tmp_path / "fake-home-1031-mismatch"
        _write_stop_hook_transcript(
            fake_home, worktree, claude_session_id, _SENTINEL_918_STAGE_COMPLETE
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        runner = CliRunner()
        with freeze_time(datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)):
            result = runner.invoke(
                main,
                ["signal-stop"],
                input=json.dumps(
                    {
                        "session_id": claude_session_id,
                        "cwd": str(worktree),
                        "hook_event_name": "Stop",
                    }
                ),
            )
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status != SessionStatus.COMPLETED

        task = next(
            t for t in load_dev_queue().tasks if t.ticket_id == self.SEED_TICKET_ID
        )
        assert task.status == QueueItemStatus.RUNNING
        assert task.stage == Stage.REVIEW
        assert task.disposition is None

        events = read_events(
            consumer="test-1031-mismatch",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert events == []
        assert daemon.stop_calls == []

    def test_signal_stop_race_already_failed_task_completes_and_emits_race_event(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """GitHub #1692: a task raced to FAILED by a concurrent caller must now
        complete the leaked session (supersedes #1189's opposite assertion).

        Mirrors ``test_signal_stop_stage_mismatch_does_not_orphan_task_or_
        complete_session`` structurally, except the dev-queue task is already
        FAILED/abandoned with a matching session_id (instead of advanced to
        REVIEW) by the time signal_stop's own lookup runs, while the Stop-
        hook's own transcript carries an ordinary successful sentinel. Unlike
        the stage-mismatch case -- where a still-advancing worker may
        legitimately produce a later matching-stage sentinel -- a task raced
        to a genuinely terminal status under this exact session_id will never
        be given another leg by any dispatch path, so completing the session
        here is safe: it stops the leaked DAEMON worker instead of leaving it
        orphaned until the wall-clock reaper notices. The task row itself
        stays byte-for-byte unchanged -- this fix only unblocks the session
        side.
        """
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path,
            "sess-1189-race",
            "worktree-1189-race",
            surface_ref="sfref-1189-race",
        )
        write_clients_yaml(staged_client("test-client", "/tmp/ws-test"))
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id=self.SEED_TICKET_ID,
                        client="test-client",
                        # Already raced to terminal FAILED by a concurrent
                        # caller before this signal_stop's own lookup runs.
                        status=QueueItemStatus.FAILED,
                        session_id=session.id,
                        stage=Stage.IMPL,
                        disposition="abandoned",
                    )
                ]
            )
        )
        self._write_headless_context(worktree, session_id=session.id)

        # Prefix must match surface_ref="sfref-1189-race" (stale-hook guard,
        # sessions.py ~:731-737) or the hook is dropped before it's parsed --
        # a non-None surface_ref is required (#1273) so this regression test
        # actually exercises the landed_terminal=False path instead of
        # trivially passing via the surface_ref-gated daemon-stop guard
        # short-circuiting on surface_ref=None.
        claude_session_id = "sfref-1189-race-uuid"
        fake_home = tmp_path / "fake-home-1189-race"
        _write_stop_hook_transcript(
            fake_home, worktree, claude_session_id, _SENTINEL_918_STAGE_COMPLETE
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        runner = CliRunner()
        with freeze_time(datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)):
            result = runner.invoke(
                main,
                ["signal-stop"],
                input=json.dumps(
                    {
                        "session_id": claude_session_id,
                        "cwd": str(worktree),
                        "hook_event_name": "Stop",
                    }
                ),
            )
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED

        # Task-side invariants are untouched -- this fix only unblocks the
        # session side of the race.
        task = next(
            t for t in load_dev_queue().tasks if t.ticket_id == self.SEED_TICKET_ID
        )
        assert task.status == QueueItemStatus.FAILED
        assert task.disposition == "abandoned"

        completed_events = read_events(
            consumer="test-1189-race",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert len(completed_events) == 1
        assert completed_events[0].payload["task_already_terminal"] is True

        race_miss_events = read_events(
            consumer="test-1189-race-miss",
            event_types=[OrchestratorEventType.SENTINEL_RACE_MISS],
        )
        assert len(race_miss_events) == 1

        assert daemon.stop_calls == ["sfref-1189-race"]

    def test_signal_stop_schema_version_unsupported_reverts_to_pending_under_cap(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """schema_version_unsupported sentinel with attempts < cap → task PENDING.

        GitHub #2401: a deterministic parse failure (retrying will not
        produce a different schema_version in the running parser binary) no
        longer lands the task terminal FAILED on the first occurrence -- it
        now shares the same evidence-based attempt cap as validation_failed
        (mirrors test_signal_stop_validation_failed_reverts_to_pending_under_
        cap), landing FAILED only once the cap is reached.
        """
        import datetime as dt

        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path,
            "sess-263-schema-unsupported",
            "worktree-263-schema-unsupported",
            surface_ref="sfref-263-schema",
        )
        write_clients_yaml(staged_client("test-client", "/tmp/ws-test"))
        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session.id,
                    attempts=1,
                )
            ]
        )
        save_dev_queue(dev_store)
        self._write_headless_context(worktree, session_id=session.id)

        # Prefix must match surface_ref="sfref-263-schema" (stale-hook guard,
        # sessions.py ~:731-737) or the hook is dropped before it's parsed.
        claude_session_id = "sfref-263-schema-uuid"
        fake_home = tmp_path / "fake-home-263-schema-unsupported"
        _write_stop_hook_transcript(
            fake_home,
            worktree,
            claude_session_id,
            _SENTINEL_263_SCHEMA_VERSION_UNSUPPORTED,
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        hook_time = dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED

        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        assert task.status == QueueItemStatus.PENDING
        assert task.session_id is None

    def test_signal_stop_schema_version_unsupported_marks_failed_at_cap(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """schema_version_unsupported sentinel with attempts >= cap → task FAILED.

        GitHub #2401: once a task hits the shared hard cap
        (_VALIDATION_FAILED_MAX_ATTEMPTS=3) on repeated identical
        deterministic-parse rejections, it must be marked FAILED to stop
        infinite re-dispatch -- mirrors
        test_signal_stop_validation_failed_marks_failed_at_cap. Preserves the
        #1273 leaked-daemon-stop coverage the pre-#2401 unconditional-FAILED
        test carried.
        """
        import datetime as dt

        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient
        from cw.reconcile import _VALIDATION_FAILED_MAX_ATTEMPTS

        worktree, session = self._setup_headless_session(
            tmp_path,
            "sess-263-schema-unsupported-cap",
            "worktree-263-schema-unsupported-cap",
            surface_ref="sfref-263-schema",
        )
        write_clients_yaml(staged_client("test-client", "/tmp/ws-test"))
        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session.id,
                    attempts=_VALIDATION_FAILED_MAX_ATTEMPTS,
                )
            ]
        )
        save_dev_queue(dev_store)
        self._write_headless_context(worktree, session_id=session.id)

        # Prefix must match surface_ref="sfref-263-schema" (stale-hook guard,
        # sessions.py ~:731-737) or the hook is dropped before it's parsed.
        claude_session_id = "sfref-263-schema-uuid"
        fake_home = tmp_path / "fake-home-263-schema-unsupported-cap"
        _write_stop_hook_transcript(
            fake_home,
            worktree,
            claude_session_id,
            _SENTINEL_263_SCHEMA_VERSION_UNSUPPORTED,
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        hook_time = dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        # GitHub #1189: this same call lands the task terminal-FAILED via a
        # BlockedResult, so `routed` must be False and signal_stop must NOT
        # also complete the session.
        assert updated.status != SessionStatus.COMPLETED

        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        assert task.status == QueueItemStatus.FAILED
        assert daemon.stop_calls == ["sfref-263-schema"]
        # GitHub #2401: every FAILED/abandoned landing now persists the
        # rejected sentinel (closes the #1266 gap for this branch).
        assert task.last_blocked_result is not None
        assert task.last_blocked_result["blocker"]["reason"] == (
            BLOCKER_REASON_SCHEMA_VERSION_UNSUPPORTED
        )

    def test_signal_stop_unknown_blocker_reason_marks_failed(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Unknown blocker reason → task FAILED (terminal, but never false success).

        #263 Bug A: unrecognised BlockedResult reasons must not perpetually
        re-dispatch via PENDING — they need a TERMINAL state. #750: that terminal
        state must NOT be COMPLETED — a BlockedResult carries no success signal,
        and COMPLETED silently retires unshipped work as "shipped" (the #728
        loss). FAILED satisfies both: terminal (no re-burn) and honest
        (operator-visible, not a phantom completion). #2405: re-dispatch is
        bounded by the shared attempt cap, so FAILED is pinned at the cap.
        """
        from cw.auto_dev_result import BlockedResult, Blocker
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.reconcile import (
            _VALIDATION_FAILED_MAX_ATTEMPTS,
            _apply_sentinel_to_task,
        )

        _worktree, session = self._setup_headless_session(
            tmp_path, "sess-263-unknown-reason", "worktree-263-unknown-reason"
        )
        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session.id,
                    attempts=_VALIDATION_FAILED_MAX_ATTEMPTS,
                )
            ]
        )
        save_dev_queue(dev_store)

        sentinel = BlockedResult(
            blocker=Blocker(
                stage="unknown",
                reason="unknown_reason_xyz",
                details="test: unrecognised reason code",
            )
        )
        outcome = _apply_sentinel_to_task(self.SEED_TICKET_ID, session, sentinel)

        assert outcome.routed is False
        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        assert task.status == QueueItemStatus.FAILED

    def test_signal_stop_unrecognized_reason_marks_failed_and_stops_daemon(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """GitHub #1273: a BlockedResult catch-all FAILED landing must also
        stop the leaked daemon worker.

        Mirrors ``test_signal_stop_schema_version_unsupported_marks_failed``'s
        structure but drives the malformed/unrecognized-reason sentinel
        through the real signal-stop CLI path: ``_route_blocked_result_to_
        task`` lands the task terminal-FAILED (``routed=False``,
        ``landed_terminal=True``), and since that call itself just wrote the
        terminal state (not a stage mismatch or a race-to-terminal), signal_
        stop must stop the now-leaked DAEMON worker even though it never
        marks the session COMPLETED. #2405: the catch-all shares the attempt
        cap, so the terminal landing is pinned at the cap.
        """
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient
        from cw.reconcile import _VALIDATION_FAILED_MAX_ATTEMPTS

        worktree, session = self._setup_headless_session(
            tmp_path,
            "sess-catchall",
            "worktree-catchall",
            surface_ref="sfref-catchall",
        )
        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session.id,
                    attempts=_VALIDATION_FAILED_MAX_ATTEMPTS,
                )
            ]
        )
        save_dev_queue(dev_store)
        self._write_headless_context(worktree, session_id=session.id)

        # Prefix must match surface_ref="sfref-catchall" (stale-hook guard,
        # sessions.py ~:731-737) or the hook is dropped before it's parsed.
        claude_session_id = "sfref-catchall-uuid"
        fake_home = tmp_path / "fake-home-catchall"
        _write_stop_hook_transcript(
            fake_home, worktree, claude_session_id, _SENTINEL_918_MALFORMED
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            }
        )
        hook_time = datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        assert task.status == QueueItemStatus.FAILED
        assert task.disposition == "abandoned"

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status != SessionStatus.COMPLETED
        assert daemon.stop_calls == ["sfref-catchall"]

    def test_signal_stop_finds_sentinel_via_worktree_path_fallback(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """EnterWorktree cwd shift: fallback to session.worktree_path for transcript.

        When auto-dev-impl calls EnterWorktree, Claude Code shifts the active
        cwd to a nested worktree inside .claude/worktrees/<slug>. The Stop hook
        fires with the nested worktree cwd, but the transcript lives in the
        dispatch worktree's project dir.

        signal_stop must fall back to session.worktree_path when the cwd-based
        lookup returns None so the session completes in the same Stop hook turn
        rather than deferring to reconcile. See GitHub issue #799.
        """
        import datetime as dt

        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path, "sess-799", "dispatch-worktree-799"
        )
        dev_store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=self.SEED_TICKET_ID,
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=session.id,
                    attempts=1,
                    # Matches _SENTINEL_285_SHIPPED's stage_reached
                    # ("stage5_post_create") so the #1019/#1031 stage-match
                    # guard accepts the route.
                    stage=Stage.FINALIZE,
                )
            ]
        )
        save_dev_queue(dev_store)

        # Transcript lives under the DISPATCH worktree's project dir.
        claude_session_id = "uuid-799-fallback"
        fake_home = tmp_path / "fake-home-799"
        _write_stop_hook_transcript(
            fake_home, worktree, claude_session_id, _SENTINEL_285_SHIPPED
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        # Simulate EnterWorktree: nested worktree dir with cw-context.json
        # (Claude Code copies hook settings into nested worktrees, so the
        # Stop hook still fires and _resolve_signal_stop_context succeeds
        # even though cwd is the nested path).
        nested_worktree = worktree / ".claude" / "worktrees" / "peppy-finding-tide"
        (nested_worktree / ".claude").mkdir(parents=True, exist_ok=True)
        self._write_headless_context(nested_worktree, session_id=session.id)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        # Stop hook fires with the NESTED worktree as cwd.
        hook_time = dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
        hook_stdin = json.dumps(
            {
                "session_id": claude_session_id,
                "cwd": str(nested_worktree),
                "hook_event_name": "Stop",
            }
        )
        runner = CliRunner()
        with freeze_time(hook_time):
            result = runner.invoke(main, ["signal-stop"], input=hook_stdin)
        assert result.exit_code == 0, result.output

        # Session must be COMPLETED immediately — not deferred to reconcile.
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED

        # No TIMED_OUT event.
        timed_out_events = read_events(
            consumer="test-799-no-timed-out",
            event_types=[OrchestratorEventType.SESSION_TIMED_OUT],
        )
        assert not any(
            e.payload.get("session_id") == session.id for e in timed_out_events
        )

    def test_signal_stop_later_stage_sentinel_completes_session(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """GitHub #1149 incident repro: a LATER-stage sentinel
        (stage_reached=stage4b_pr_create/FINALIZE against an IMPL-stage task,
        no signoff gate configured) must route via the shared staged-advance
        authority's "later" walk and complete the session -- not silently
        no-op and re-fire on every subsequent Stop-hook turn, as it did
        before the #1149 R1 walk was added (the row would sit at IMPL
        forever, `apply_staged_decision`'s equality-only stage check would
        reject the FINALIZE-stage payload every time).
        """
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path, "sess-1149-later", "worktree-1149-later"
        )
        write_clients_yaml(staged_client("test-client", "/tmp/ws-test"))
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id=self.SEED_TICKET_ID,
                        client="test-client",
                        status=QueueItemStatus.RUNNING,
                        session_id=session.id,
                        # Row sits at IMPL; the sentinel self-escalated to
                        # FINALIZE. No task.signoff configured, so the walk
                        # crosses REVIEW without gating.
                        stage=Stage.IMPL,
                        attempts=1,
                    )
                ]
            )
        )
        self._write_headless_context(worktree, session_id=session.id)

        claude_session_id = "uuid-1149-later"
        fake_home = tmp_path / "fake-home-1149-later"
        _write_stop_hook_transcript(
            fake_home, worktree, claude_session_id, _SENTINEL_1149_LATER_STAGE_BLOCKED
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )

        runner = CliRunner()
        with freeze_time(datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)):
            result = runner.invoke(
                main,
                ["signal-stop"],
                input=json.dumps(
                    {
                        "session_id": claude_session_id,
                        "cwd": str(worktree),
                        "hook_event_name": "Stop",
                    }
                ),
            )
        assert result.exit_code == 0, result.output

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED

        task = next(
            t for t in load_dev_queue().tasks if t.ticket_id == self.SEED_TICKET_ID
        )
        # The walk landed at FINALIZE and Rule 5 routed the blocked status
        # there -- the row is no longer stuck at IMPL.
        assert task.stage == Stage.FINALIZE
        assert task.status == QueueItemStatus.BLOCKED_ON_USER

        events = read_events(
            consumer="test-1149-later",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert len(events) == 1
        assert events[0].payload["session_id"] == session.id

    # ------------------------------------------------------------------
    # #2135: the Stop-hook abandoned-exit park
    # ------------------------------------------------------------------

    _PARK_CSID = "uuid-2135-park"

    def _seed_park_case(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        name: str,
        records: list[dict[str, object]] | None,
        *,
        context_ticket_id: str | None = SEED_TICKET_ID,
        transcript_anchor: Path | None = None,
        drop_worktree_path: bool = False,
        master_switch: bool = True,
        ticket_override: bool | None = True,
        marker: object = _CURRENT_MARKER,
        marker_overrides: dict[str, object] | None = None,
        stage: Stage = _PARK_ROW_STAGE,
    ) -> tuple[Session, Path, FakeNativeDaemonClient]:
        """Seed a headless session + RUNNING task + a hand-built transcript.

        Returns ``(session, worktree, daemon)``. *records* is written under the
        Claude project dir of *transcript_anchor* (the worktree by default);
        ``None`` writes no transcript at all. The transcript is still seeded
        because the park's remaining transcript read is a *negative*-evidence
        guard: it may only suppress a park, never cause one.

        *marker* is the ``park_comment_marker`` written into cw-context.json.
        :data:`_CURRENT_MARKER` builds a well-formed marker covering the seeded
        session, ticket and row stage; :data:`_NO_MARKER` omits the key; any
        other value is written verbatim (the malformed cases). Field-level
        tweaks of the well-formed marker go through *marker_overrides*.

        *stage* is the RUNNING row's stage (default :data:`_PARK_ROW_STAGE`,
        i.e. ``Stage.PLAN``), threaded into both the seeded ``TicketTask`` and
        the default :data:`_CURRENT_MARKER`'s own ``stage`` -- a #2228 case
        seeding ``Stage.REVIEW`` passes it here so the two stay equal.

        The #2135 park ships dark, so every case that expects it to fire must
        arm it: *master_switch* writes ``park_on_abandoned_exit_enabled`` into
        ``orchestrator.yaml`` and *ticket_override* (None leaves the row's map
        unset) seeds the row's ticket-level override. Both default to armed so
        the behavioural tests below read as they did pre-gate; the gating
        tests flip them.
        """
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path, f"sess-2135-{name}", f"worktree-2135-{name}"
        )
        if drop_worktree_path:
            state = load_state()
            stored = next(s for s in state.sessions if s.id == session.id)
            stored.worktree_path = None
            save_state(state)
            session = stored
        park_map = (
            None
            if ticket_override is None
            else {PARK_ON_ABANDONED_EXIT_KEY: ticket_override}
        )
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id=self.SEED_TICKET_ID,
                        client="test-client",
                        status=QueueItemStatus.RUNNING,
                        session_id=session.id,
                        attempts=1,
                        stage=stage,
                        park_on_abandoned_exit=park_map,
                    )
                ]
            )
        )
        orchestrator_config_file().parent.mkdir(parents=True, exist_ok=True)
        orchestrator_config_file().write_text(
            f"park_on_abandoned_exit_enabled: {str(master_switch).lower()}\n"
        )
        # The gate is fail-closed on an unknown client, so the row's client
        # must be registered even when the ticket-level map does the arming.
        write_clients_yaml(ClientSpec("test-client", default_path("ws-2135")))
        self._write_headless_context(
            worktree,
            session_id=session.id,
            ticket_id=context_ticket_id,
            extra=_park_marker_extra(session.id, marker, marker_overrides, stage=stage),
        )
        fake_home = tmp_path / f"fake-home-2135-{name}"
        if records is not None:
            _write_transcript_records(
                fake_home,
                transcript_anchor if transcript_anchor is not None else worktree,
                records,
                filename=f"{self._PARK_CSID}.jsonl",
            )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )
        return session, worktree, daemon

    def _invoke_stop(self, cwd: Path, **payload: object) -> Result:
        import datetime as dt

        body: dict[str, object] = {
            "session_id": self._PARK_CSID,
            "cwd": str(cwd),
            "hook_event_name": "Stop",
        }
        body.update(payload)
        runner = CliRunner()
        with freeze_time(dt.datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)):
            result = runner.invoke(main, ["signal-stop"], input=json.dumps(body))
        assert result.exit_code == 0, result.output
        return result

    @staticmethod
    def _park_event_counts(name: str) -> tuple[int, int]:
        """(SESSION_NEEDS_ATTENTION, TASK_TRANSITION) counts for this ticket."""
        attention = read_events(
            consumer=f"t2135-att-{name}",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        transitions = read_events(
            consumer=f"t2135-tr-{name}",
            event_types=[OrchestratorEventType.TASK_TRANSITION],
        )
        return len(attention), len(transitions)

    def _reload_task(self) -> TicketTask:
        from cw.dev_queue import load_dev_queue

        return next(
            t for t in load_dev_queue().tasks if t.ticket_id == self.SEED_TICKET_ID
        )

    def test_signal_stop_parks_row_on_abandoned_exit_evidence(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A covering park marker with no sentinel routes the row (#2135).

        The session is deliberately left ACTIVE and the daemon worker is left
        running: the park is reversible by a late sentinel through the #918
        rescue path.
        """
        from cw.models import QueueItemStatus

        session, worktree, daemon = self._seed_park_case(
            tmp_path, monkeypatch, "park", _PARK_BENIGN_RECORDS
        )

        self._invoke_stop(worktree)

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.ACTIVE
        task = self._reload_task()
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "stopped_without_sentinel"
        assert task.session_id == session.id
        assert self._park_event_counts("park") == (1, 1)
        attention = read_events(
            consumer="t2135-lane",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert [e.payload["lane"] for e in attention] == [session.lane]
        for event_type in (
            OrchestratorEventType.SESSION_COMPLETED,
            OrchestratorEventType.SESSION_TIMED_OUT,
        ):
            events = read_events(
                consumer=f"t2135-terminal-{event_type}", event_types=[event_type]
            )
            assert not any(e.payload.get("session_id") == session.id for e in events)
        assert daemon.stop_calls == []

    def test_signal_stop_parks_row_on_abandoned_exit_evidence_review_stage(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The same #2135 park, on a REVIEW-stage row (#2228 wiring).

        Mirrors ``test_signal_stop_parks_row_on_abandoned_exit_evidence``
        exactly, parametrized onto ``Stage.REVIEW`` -- the row this ticket's
        new review-stage park-marker clauses (blocking-findings,
        operator-actionable) stamp for.
        """
        from cw.models import QueueItemStatus

        session, worktree, daemon = self._seed_park_case(
            tmp_path,
            monkeypatch,
            "park-review",
            _PARK_BENIGN_RECORDS,
            stage=Stage.REVIEW,
        )

        self._invoke_stop(worktree)

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.ACTIVE
        task = self._reload_task()
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "stopped_without_sentinel"
        assert task.session_id == session.id
        assert self._park_event_counts("park-review") == (1, 1)
        attention = read_events(
            consumer="t2135-lane-review",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert [e.payload["lane"] for e in attention] == [session.lane]
        for event_type in (
            OrchestratorEventType.SESSION_COMPLETED,
            OrchestratorEventType.SESSION_TIMED_OUT,
        ):
            events = read_events(
                consumer=f"t2135-terminal-review-{event_type}", event_types=[event_type]
            )
            assert not any(e.payload.get("session_id") == session.id for e in events)
        assert daemon.stop_calls == []

    def test_signal_stop_park_is_idempotent_across_repeat_fires(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A second sentinel-less Stop must not re-emit or re-stamp (#2135)."""
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, "twice", _PARK_BENIGN_RECORDS
        )

        self._invoke_stop(worktree)
        self._invoke_stop(worktree)

        assert self._reload_task().status == QueueItemStatus.BLOCKED_ON_USER
        assert self._park_event_counts("twice") == (1, 1)

    def test_signal_stop_parks_on_a_marker_of_any_age(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """B4: ``posted_at`` carries no age semantics.

        A marker stamped in 2000 and one stamped in 2099 both park under the
        frozen 2026 Stop clock -- if the hook ever grew an expiry it would be a
        timer, which ARCHITECTURE.md §7.13 forbids.
        """
        from cw.models import QueueItemStatus

        for name, posted_at in (
            ("ancient", "2000-01-01T00:00:00+00:00"),
            ("future", "2099-01-01T00:00:00+00:00"),
        ):
            _session, worktree, _daemon = self._seed_park_case(
                tmp_path,
                monkeypatch,
                f"age-{name}",
                _PARK_BENIGN_RECORDS,
                marker_overrides={"posted_at": posted_at},
            )

            self._invoke_stop(worktree)

            assert self._reload_task().status == QueueItemStatus.BLOCKED_ON_USER

    def test_signal_stop_defers_when_no_marker_is_present(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No marker means no evidence: defer, and never touch the transcript."""
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, "no-marker", _PARK_BENIGN_RECORDS, marker=_NO_MARKER
        )
        lookups = self._count_transcript_lookups(monkeypatch)

        self._invoke_stop(worktree)

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts("no-marker") == (0, 0)
        assert lookups == []

    def test_signal_stop_defers_when_the_producer_died_between_post_and_marker(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The comment really was posted, but the stamp never ran (#2135).

        The transcript carries the full ``gh issue comment`` tool call and its
        successful result -- the exact evidence the deleted shell-parsing
        detector read. The hook must not see it: commands are never positive
        evidence, so a producer that died before the stamp defers.
        """
        from cw.models import QueueItemStatus

        body = (
            "## Pending Verification Scan\n\nPremises pending verification."
            "\n\n<!-- cw-agent-authored -->"
        )
        records: list[dict[str, object]] = [
            {
                "type": "assistant",
                "timestamp": "2026-01-01T00:02:00+00:00",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_frame",
                            "name": "Bash",
                            "input": {
                                "command": (
                                    f"gh issue comment {self.SEED_TICKET_ID} "
                                    f'--body "{body}"'
                                )
                            },
                        }
                    ],
                },
            },
            _frame_tool_result_record(
                "https://github.com/o/r/issues/137#issuecomment-1",
                "2026-01-01T00:02:30+00:00",
            ),
        ]
        _session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, "producer-died", records, marker=_NO_MARKER
        )
        lookups = self._count_transcript_lookups(monkeypatch)

        self._invoke_stop(worktree)

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts("producer-died") == (0, 0)
        assert lookups == []

    @pytest.mark.parametrize(
        ("case", "overrides"),
        [
            pytest.param("session", {"session_id": "sess-somebody-else"}, id="session"),
            pytest.param("ticket", {"ticket_id": "999"}, id="ticket"),
            pytest.param("stage", {"stage": Stage.REVIEW.value}, id="stage"),
        ],
    )
    def test_signal_stop_defers_for_a_stale_marker(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        case: str,
        overrides: dict[str, object],
    ) -> None:
        """A marker that does not cover this session/ticket/row-stage is inert."""
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path,
            monkeypatch,
            f"stale-{case}",
            _PARK_BENIGN_RECORDS,
            marker_overrides=overrides,
        )
        lookups = self._count_transcript_lookups(monkeypatch)

        self._invoke_stop(worktree)

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts(f"stale-{case}") == (0, 0)
        assert lookups == []

    @pytest.mark.parametrize(
        ("case", "marker"),
        [
            pytest.param("none", None, id="none"),
            pytest.param("string", "nope", id="not-a-dict"),
            pytest.param(
                "missing-field",
                {"stage": "plan", "session_id": "x", "posted_at": _PARK_POSTED_AT},
                id="missing-field",
            ),
            pytest.param(
                "naive",
                {
                    "ticket_id": "137",
                    "stage": "plan",
                    "session_id": "x",
                    "posted_at": "2026-01-01T00:03:00",
                },
                id="naive-timestamp",
            ),
            pytest.param(
                "unknown-stage",
                {
                    "ticket_id": "137",
                    "stage": "nonsense",
                    "session_id": "x",
                    "posted_at": _PARK_POSTED_AT,
                },
                id="unknown-stage",
            ),
            pytest.param(
                "extra",
                {
                    "ticket_id": "137",
                    "stage": "plan",
                    "session_id": "x",
                    "posted_at": _PARK_POSTED_AT,
                    "attempt": 2,
                },
                id="extra-field",
            ),
        ],
    )
    def test_signal_stop_defers_for_a_malformed_marker(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        case: str,
        marker: object,
    ) -> None:
        """A malformed marker is an absent marker: exit 0, defer, no raise."""
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path,
            monkeypatch,
            f"malformed-{case}",
            _PARK_BENIGN_RECORDS,
            marker=marker,
        )

        self._invoke_stop(worktree)  # asserts exit_code == 0: nothing raised

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts(f"malformed-{case}") == (0, 0)

    def test_signal_stop_keeps_the_marker_across_a_deferred_stop(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The hook's own _clear_agent_spawn_stamp write must not eat it."""
        _session, worktree, _daemon = self._seed_park_case(
            tmp_path,
            monkeypatch,
            "marker-survives",
            _PARK_BENIGN_RECORDS,
            master_switch=False,
            ticket_override=None,
        )

        self._invoke_stop(worktree)

        context = json.loads(
            (worktree / ".claude" / "cw-context.json").read_text(encoding="utf-8")
        )
        assert PARK_COMMENT_MARKER_KEY in context

    # -- B7: the marker-relative sentinel-frame guard -----------------------

    @pytest.mark.parametrize(
        ("case", "records"),
        [
            pytest.param(
                "partial-open",
                [_ul_record(f'{_OPEN_SENTINEL}\n{{"ticket_id": "137"', _PARK_AFTER)],
                id="partial-open-frame",
            ),
            pytest.param(
                "close-only",
                [_ul_record(_CLOSE_SENTINEL, _PARK_AFTER)],
                id="close-marker-only",
            ),
            pytest.param(
                "placeholder",
                [
                    _ul_record(
                        f"{_OPEN_SENTINEL}\n"
                        '{"ticket_id": "<ticket-id>",'
                        ' "status": "<stage_complete | blocked>"}\n'
                        f"{_CLOSE_SENTINEL}",
                        _PARK_AFTER,
                    )
                ],
                id="complete-placeholder-frame",
            ),
            pytest.param(
                "tool-result",
                [_frame_tool_result_record(_OPEN_SENTINEL, _PARK_AFTER)],
                id="frame-in-a-tool-result",
            ),
            pytest.param(
                "no-timestamp",
                [_ul_record(_OPEN_SENTINEL)],
                id="frame-record-without-a-timestamp",
            ),
            pytest.param(
                "naive-timestamp",
                [_ul_record(_OPEN_SENTINEL, "2026-01-01T00:04:00")],
                id="frame-record-with-a-naive-timestamp",
            ),
        ],
    )
    def test_signal_stop_defers_when_a_frame_follows_the_marker(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        case: str,
        records: list[dict[str, object]],
    ) -> None:
        """B7: a stamp followed by any frame text is left to the ordinary paths.

        A truncated, unpaired or placeholder frame parses to ``None``, so the
        hook reaches its no-sentinel branch -- and stamping
        ``stopped_without_sentinel`` there would hide the real blocker reason
        behind the wrong disposition. An unorderable record timestamp counts as
        after the marker, the conservative direction.
        """
        from cw.models import QueueItemStatus

        session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, f"frame-{case}", records
        )

        self._invoke_stop(worktree)

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.ACTIVE
        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts(f"frame-{case}") == (0, 0)

    def test_signal_stop_defers_when_the_transcript_cannot_be_read(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Soundness RISK 2: unreadable is evidence, not absence.

        The ``Path.open`` patch is scoped to the seeded transcript filename:
        ``signal_stop`` takes ``sessions_lock()`` first, which opens its own
        lock file, and a blanket patch would break that before the guard runs.
        It also keeps the case meaningful when the suite runs as root.
        """
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, "unreadable", _PARK_BENIGN_RECORDS
        )
        real_open: Callable[..., object] = Path.open
        target = f"{self._PARK_CSID}.jsonl"

        def _scoped_open(self: Path, *args: object, **kwargs: object) -> object:
            if self.name == target:
                msg = "permission denied"
                raise PermissionError(msg)
            return real_open(self, *args, **kwargs)

        monkeypatch.setattr("pathlib.Path.open", _scoped_open)

        self._invoke_stop(worktree)

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts("unreadable") == (0, 0)

    def test_signal_stop_defers_on_a_torn_final_transcript_line(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A half-written final record is exactly the partial frame A5 defers."""
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, "torn", _PARK_BENIGN_RECORDS
        )
        transcript = claude_project_dir(str(worktree)) / f"{self._PARK_CSID}.jsonl"
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(f'{{"type": "assistant", "text": "{_OPEN_SENTINEL} {{"')

        self._invoke_stop(worktree)

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts("torn") == (0, 0)

    def test_signal_stop_parks_when_the_frame_text_precedes_the_marker(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A narrated open marker BEFORE the stamp is not a landing sentinel."""
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path,
            monkeypatch,
            "frame-before",
            [_ul_record(f"About to emit {_OPEN_SENTINEL}", _PARK_BEFORE)],
        )

        self._invoke_stop(worktree)

        assert self._reload_task().status == QueueItemStatus.BLOCKED_ON_USER
        assert self._park_event_counts("frame-before") == (1, 1)

    def test_signal_stop_parks_when_a_frame_is_quoted_only_in_user_prose(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The guard walks the sentinel scan's own record set: user prose is
        invisible to both, so the prompt's schema example cannot suppress."""
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path,
            monkeypatch,
            "prose-frame",
            [
                _user_prose_record(
                    f"emit {_OPEN_SENTINEL} ... {_CLOSE_SENTINEL}", _PARK_AFTER
                )
            ],
        )

        self._invoke_stop(worktree)

        assert self._reload_task().status == QueueItemStatus.BLOCKED_ON_USER
        assert self._park_event_counts("prose-frame") == (1, 1)

    def test_signal_stop_routes_a_complete_frame_through_the_sentinel_path(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A well-formed sentinel is never a park, marker or no marker."""
        from cw.models import QueueItemStatus

        records = [_ul_record(_SENTINEL_251_NO_OP, _PARK_AFTER)]
        session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, "complete-frame", records
        )

        self._invoke_stop(worktree)

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        task = self._reload_task()
        assert task.status == QueueItemStatus.COMPLETED
        assert task.disposition != "stopped_without_sentinel"

    def test_signal_stop_park_falls_back_to_the_session_worktree_project_dir(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#799: an EnterWorktree-shifted hook cwd still finds the transcript."""
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, "799", _PARK_BENIGN_RECORDS
        )
        nested = worktree / "nested"
        nested.mkdir()
        self._write_headless_context(
            nested,
            session_id=_session.id,
            extra=_park_marker_extra(_session.id, _CURRENT_MARKER, None),
        )

        self._invoke_stop(nested)

        assert self._reload_task().status == QueueItemStatus.BLOCKED_ON_USER
        assert self._park_event_counts("799") == (1, 1)

    def test_signal_stop_defers_when_only_the_second_transcript_carries_the_frame(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The frame guard reads every transcript that exists, not the first.

        The hook cwd is shifted to a nested dir whose project dir holds a
        transcript with NO frame, while the session worktree's project dir holds
        the frame. ``_parse_headless_sentinel`` falls back to the second
        location when the first yields no sentinel, so a guard that stopped at
        the first existing file would park the row on a frame it never read.
        """
        from cw.models import QueueItemStatus

        name = "two-locations"
        session, worktree, _daemon = self._seed_park_case(
            tmp_path,
            monkeypatch,
            name,
            [_ul_record(_OPEN_SENTINEL, _PARK_AFTER)],
        )
        nested = worktree / "nested"
        nested.mkdir()
        self._write_headless_context(
            nested,
            session_id=session.id,
            extra=_park_marker_extra(session.id, _CURRENT_MARKER, None),
        )
        _write_transcript_records(
            tmp_path / f"fake-home-2135-{name}",
            nested,
            _PARK_BENIGN_RECORDS,
            filename=f"{self._PARK_CSID}.jsonl",
        )

        self._invoke_stop(nested)

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts(name) == (0, 0)

    def test_signal_stop_defers_when_no_transcript_is_reachable(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A11: without a transcript a frame cannot be ruled out, so defer.

        Conservative by design -- the cost is a silent non-park, never a false
        one.
        """
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, "no-transcript", None, drop_worktree_path=True
        )

        self._invoke_stop(worktree)

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts("no-transcript") == (0, 0)

    def test_signal_stop_defers_without_a_claude_session_id(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A non-str hook ``session_id`` means no transcript to key on."""
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, "no-csid", _PARK_BENIGN_RECORDS
        )

        self._invoke_stop(worktree, session_id=None)

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts("no-csid") == (0, 0)

    def test_signal_stop_defers_without_a_ticket_id(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No ticket id in cw-context.json → nothing to route."""
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path,
            monkeypatch,
            "no-ticket",
            _PARK_BENIGN_RECORDS,
            context_ticket_id=None,
        )

        self._invoke_stop(worktree)

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts("no-ticket") == (0, 0)

    def test_signal_stop_pending_background_tasks_defer_before_the_park(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The earlier background_tasks guard still short-circuits the hook."""
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, "bg-tasks", _PARK_BENIGN_RECORDS
        )

        self._invoke_stop(worktree, background_tasks=[{"id": "bg-1"}])

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts("bg-tasks") == (0, 0)

    # -- the default-off gate (operator round 4, findings 2 and 3) ---------

    @staticmethod
    def _count_marker_reads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
        """Count marker reads, preserving the real result."""
        from cw.models import read_park_comment_marker

        calls: list[int] = []

        def _counting(context: Mapping[str, object]) -> object:
            calls.append(1)
            return read_park_comment_marker(context)

        monkeypatch.setattr(
            "cw.cli.stop_hook.park.read_park_comment_marker", _counting, raising=True
        )
        return calls

    @staticmethod
    def _count_transcript_lookups(monkeypatch: pytest.MonkeyPatch) -> list[int]:
        """Count the park path's transcript lookups, preserving the real result.

        ``claude_project_dir`` is imported into ``cw.cli.stop_hook.park`` for the
        park path alone -- the sentinel parse resolves its own transcript
        inside ``cw.cli._sentinels`` -- so patching it there counts exactly the
        transcript I/O this feature added.
        """
        calls: list[int] = []

        def _counting(path: str | Path) -> Path:
            calls.append(1)
            return claude_project_dir(path)

        monkeypatch.setattr(
            "cw.cli.stop_hook.park.claude_project_dir", _counting, raising=True
        )
        return calls

    def test_signal_stop_defers_and_does_not_scan_when_disabled_by_default(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The shipped default is dark: byte-identical to the pre-#2135 defer.

        Same evidence that parks the row above, with the master switch off --
        the row stays RUNNING, nothing is emitted, and neither the marker nor
        the transcript is read (finding 3: the park must cost nothing on the
        turn boundary it fires at).
        """
        from cw.models import QueueItemStatus

        session, worktree, daemon = self._seed_park_case(
            tmp_path,
            monkeypatch,
            "dark",
            _PARK_BENIGN_RECORDS,
            master_switch=False,
            ticket_override=None,
        )
        reads = self._count_marker_reads(monkeypatch)
        lookups = self._count_transcript_lookups(monkeypatch)

        self._invoke_stop(worktree)

        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.ACTIVE
        task = self._reload_task()
        assert task.status == QueueItemStatus.RUNNING
        assert task.disposition is None
        assert self._park_event_counts("dark") == (0, 0)
        assert daemon.stop_calls == []
        assert reads == []
        assert lookups == []

    def test_signal_stop_does_not_scan_when_no_running_row_matches(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Armed, but the cheap row precondition fails — still no reads."""
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, "no-row", _PARK_BENIGN_RECORDS
        )
        store = load_dev_queue()
        store.tasks[0].status = QueueItemStatus.BLOCKED_ON_USER
        save_dev_queue(store)
        reads = self._count_marker_reads(monkeypatch)
        lookups = self._count_transcript_lookups(monkeypatch)

        self._invoke_stop(worktree)

        assert self._park_event_counts("no-row") == (0, 0)
        assert reads == []
        assert lookups == []

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param("{ not json", id="invalid-json"),
            pytest.param('{"schema_version": 1, "tasks": "nope"}', id="schema-invalid"),
            pytest.param("[]", id="top-level-list"),
        ],
    )
    def test_signal_stop_defers_on_a_corrupt_dev_queue(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        payload: str,
    ) -> None:
        """MUST_FIX: a corrupt queue must not raise out of the Stop hook.

        ``load_dev_queue`` raises three different classes for the three shapes
        an operator can end up with on disk; all three read as "no row, defer",
        carrying one WARNING naming only the exception class.
        """
        from cw.config import dev_queue_file

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, f"corrupt-{payload[:4]}", _PARK_BENIGN_RECORDS
        )
        queue_path = dev_queue_file()
        queue_path.write_text(payload, encoding="utf-8")
        before = queue_path.read_bytes()
        reads = self._count_marker_reads(monkeypatch)
        loads = self._count_config_loads(monkeypatch)

        with caplog.at_level("WARNING", logger="cw.reconcile._shared"):
            self._invoke_stop(worktree)  # asserts exit_code == 0: nothing raised

        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "find_running_task_for_session" in warnings[0].getMessage()
        assert warnings[0].exc_info is None
        assert reads == []
        assert loads == {"orchestrator": 0, "clients": 0}
        assert queue_path.read_bytes() == before

    def test_signal_stop_does_not_park_when_the_lane_is_disabled(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Master switch on, lane map off ⇒ no park (the per-lane floor)."""
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path,
            monkeypatch,
            "lane-off",
            _PARK_BENIGN_RECORDS,
            ticket_override=None,
        )
        self._write_park_lane_yaml(tmp_config_dir, enabled=False)

        self._invoke_stop(worktree)

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts("lane-off") == (0, 0)

    def test_signal_stop_parks_when_the_lane_is_enabled(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Master switch on + lane map on + a covering marker ⇒ the row parks."""
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path,
            monkeypatch,
            "lane-on",
            _PARK_BENIGN_RECORDS,
            ticket_override=None,
        )
        self._write_park_lane_yaml(tmp_config_dir, enabled=True)

        self._invoke_stop(worktree)

        task = self._reload_task()
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "stopped_without_sentinel"
        assert self._park_event_counts("lane-on") == (1, 1)

    def test_signal_stop_does_not_park_on_an_undeclared_lane(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """MUST_FIX: a per-ticket override cannot open a lane nobody declared.

        The row rides the synthesized ``default`` lane; the client declares
        only ``fastlane``. With the master switch on and the ticket map saying
        True, a resolver that read the ticket tier first would park this row on
        a lane the operator never armed.
        """
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, "undeclared-lane", _PARK_BENIGN_RECORDS
        )
        write_clients_yaml(
            ClientSpec(
                "test-client",
                "/tmp/ws-2135",
                lanes=[
                    {
                        "name": "fastlane",
                        "park_on_abandoned_exit": {PARK_ON_ABANDONED_EXIT_KEY: True},
                    }
                ],
            )
        )

        with caplog.at_level("WARNING", logger="cw.reconcile.abandoned_exit"):
            self._invoke_stop(worktree)  # asserts exit_code == 0

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts("undeclared-lane") == (0, 0)
        warnings = [r for r in caplog.records if r.name.endswith("abandoned_exit")]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert "test-client" in message
        assert "default" in message

    @staticmethod
    def _count_config_loads(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
        """Count the park gate's two config reads, keeping their behaviour."""
        from cw.config import load_orchestrator_config

        counts = {"orchestrator": 0, "clients": 0}

        def _orchestrator() -> object:
            counts["orchestrator"] += 1
            return load_orchestrator_config()

        def _clients() -> object:
            counts["clients"] += 1
            return load_clients()

        monkeypatch.setattr(
            "cw.reconcile.abandoned_exit.load_orchestrator_config", _orchestrator
        )
        monkeypatch.setattr("cw.reconcile.abandoned_exit.load_clients", _clients)
        return counts

    def test_signal_stop_disabled_path_reads_config_at_most_once(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Round 2, finding 3: dark means no reads and one config resolution."""
        _session, worktree, _daemon = self._seed_park_case(
            tmp_path,
            monkeypatch,
            "dark-cost",
            _PARK_BENIGN_RECORDS,
            master_switch=False,
            ticket_override=None,
        )
        lookups = self._count_transcript_lookups(monkeypatch)
        loads = self._count_config_loads(monkeypatch)

        self._invoke_stop(worktree)

        assert lookups == []
        assert loads == {"orchestrator": 1, "clients": 0}

    def test_signal_stop_reads_no_config_when_no_running_row_matches(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Round 2, finding 3: the dev-queue row is checked before any config."""
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, "row-first", _PARK_BENIGN_RECORDS
        )
        store = load_dev_queue()
        store.tasks[0].status = QueueItemStatus.BLOCKED_ON_USER
        save_dev_queue(store)
        loads = self._count_config_loads(monkeypatch)

        self._invoke_stop(worktree)

        assert loads == {"orchestrator": 0, "clients": 0}

    def test_armed_running_task_checks_the_row_before_the_flag(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No RUNNING row ⇒ ``park_gate_open`` is never consulted."""
        from unittest.mock import MagicMock

        from cw.cli.stop_hook import _armed_running_task

        def _must_not_run(*_args: object) -> bool:
            msg = "the park flag must not be resolved without a RUNNING row"
            raise AssertionError(msg)

        monkeypatch.setattr(
            "cw.cli.stop_hook.park.find_running_task_for_session", lambda *_a: None
        )
        monkeypatch.setattr("cw.cli.stop_hook.park.park_gate_open", _must_not_run)
        session = MagicMock(spec=Session)
        session.id = "sess-row-first"

        assert _armed_running_task(session, self.SEED_TICKET_ID) is None

    @pytest.mark.parametrize(
        "clients_content",
        [
            b"clients: {unclosed\n",
            b"clients: [not, a, mapping]\n",
            b"clients:\n  '!bad-name':\n    workspace_path: /tmp/ws\n",
            b"\xff\xfe\x00 not utf-8",
        ],
        ids=["invalid-yaml", "non-mapping", "invalid-client-name", "undecodable"],
    )
    def test_signal_stop_defers_on_an_unreadable_clients_file(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        clients_content: bytes,
    ) -> None:
        """Round 2, finding 2: a broken clients.yaml is never a reason to park.

        The ticket-level override is on, so a gate that fell through on the
        load error would park this row on the marker it also carries.
        """
        from cw.models import QueueItemStatus

        _session, worktree, daemon = self._seed_park_case(
            tmp_path,
            monkeypatch,
            "bad-clients",
            _PARK_BENIGN_RECORDS,
        )
        clients_file().write_bytes(clients_content)
        lookups = self._count_transcript_lookups(monkeypatch)

        with caplog.at_level("WARNING", logger="cw.reconcile.abandoned_exit"):
            self._invoke_stop(worktree)  # asserts exit_code == 0: nothing raised

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts("bad-clients") == (0, 0)
        assert lookups == []
        assert daemon.stop_calls == []
        warnings = [r for r in caplog.records if r.name.endswith("abandoned_exit")]
        assert len(warnings) == 1
        assert "test-client" in warnings[0].getMessage()

    def test_signal_stop_defers_on_an_unreadable_orchestrator_file(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path,
            monkeypatch,
            "bad-orchestrator",
            _PARK_BENIGN_RECORDS,
        )
        orchestrator_config_file().write_text("park_on_abandoned_exit_enabled: [\n")
        lookups = self._count_transcript_lookups(monkeypatch)

        self._invoke_stop(worktree)

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert lookups == []

    def test_signal_stop_defers_for_a_client_missing_from_clients_yaml(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Round 2, finding 2: an unknown client parks nothing, override or not."""
        from cw.models import QueueItemStatus

        _session, worktree, _daemon = self._seed_park_case(
            tmp_path,
            monkeypatch,
            "unknown-client",
            _PARK_BENIGN_RECORDS,
        )
        write_clients_yaml(ClientSpec("someone-else", "/tmp/ws-2135"))
        lookups = self._count_transcript_lookups(monkeypatch)

        self._invoke_stop(worktree)

        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert self._park_event_counts("unknown-client") == (0, 0)
        assert lookups == []

    def _write_park_lane_yaml(self, tmp_config_dir: Path, *, enabled: bool) -> None:
        """clients.yaml giving test-client's default lane a park map."""
        write_clients_yaml(
            ClientSpec(
                "test-client",
                default_path("ws-2135"),
                lanes=[
                    {
                        "name": "default",
                        "park_on_abandoned_exit": {PARK_ON_ABANDONED_EXIT_KEY: enabled},
                    }
                ],
            )
        )

    # ------------------------------------------------------------------
    # #2458: a staged ``cw result emit`` result is routed by the Stop hook
    # even mid-background-task, and an unroutable one pages.
    # ------------------------------------------------------------------

    def _stage_emit_cli_result(
        self, session_id: str, payload: dict[str, object]
    ) -> None:
        """Persist *payload* as a prior ``cw result emit`` would have."""
        state = load_state()
        target = next(s for s in state.sessions if s.id == session_id)
        target.last_result = payload
        target.last_result_source = LastResultSource.EMIT_CLI
        save_state(state)

    def _seed_running_row(
        self, session_id: str, *, stage: Stage, attempts: int = 1
    ) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id=self.SEED_TICKET_ID,
                        client="test-client",
                        status=QueueItemStatus.RUNNING,
                        session_id=session_id,
                        attempts=attempts,
                        stage=stage,
                    )
                ]
            )
        )

    @staticmethod
    def _attention_statuses(consumer: str) -> list[object]:
        events = read_events(
            consumer=consumer,
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        return [e.payload.get("paused_status") for e in events]

    def _emit_case(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        name: str,
        *,
        payload: dict[str, object],
        stage: Stage,
        attempts: int = 1,
    ) -> tuple[Path, Session, FakeNativeDaemonClient]:
        """Seed a headless session holding a staged emit_cli *payload*.

        The session carries a ``surface_ref`` (so a daemon stop is observable)
        and the client a staged pipeline (so ``apply_staged_decision`` can
        advance). ``Path.home`` points at an empty fake home: no transcript
        exists unless the case writes one, so any routing observed below can
        only have come from the staged ``last_result``.

        The written context also carries ``staged_emit_result: True`` (#2458)
        -- ``_stage_emit_cli_result`` writes ``last_result`` directly rather
        than through ``cw result emit``, so it must also replicate that
        command's cw-context.json stamp, or the Stop hook's lock-free peek
        (which reads the stamp, never ``session.last_result``) would never
        see this fixture's staged result as staged.
        """
        from cw.native_daemon import FakeNativeDaemonClient

        worktree, session = self._setup_headless_session(
            tmp_path,
            f"sess-2458-{name}",
            f"worktree-2458-{name}",
            surface_ref=f"sfref-2458-{name}",
        )
        write_clients_yaml(staged_client("test-client", default_path("ws-test")))
        self._stage_emit_cli_result(session.id, payload)
        self._seed_running_row(session.id, stage=stage, attempts=attempts)
        self._write_headless_context(
            worktree,
            session_id=session.id,
            extra={STAGED_EMIT_RESULT_KEY: True},
        )
        fake_home = tmp_path / f"fake-home-2458-{name}"
        fake_home.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
        )
        return worktree, session, daemon

    @staticmethod
    def _plan_stage_complete_payload() -> dict[str, object]:
        """A valid stage_complete emitted at the plan stage (#2458 test 1/6)."""
        payload = _sentinel_payload(
            _SENTINEL_918_STAGE_COMPLETE,
            stage_reached="stage1_plan",
            branch=None,
            commits=[],
            fork_point_sha=None,
        )
        scope = payload["scope"]
        assert isinstance(scope, dict)
        scope["lines_actual"] = None
        return payload

    def test_signal_stop_emit_cli_stage_complete_advances_plan_to_impl(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2458 test 1: a staged non-terminal ``stage_complete`` routes.

        Coverage, not a regression fix: documents that the emit-precedence
        gate does NOT skip a non-terminal status (``_has_terminal_sentinel``
        is key presence only). No transcript exists, so the advance can only
        have come from ``last_result``.
        """
        worktree, session, daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "plan-advance",
            payload=self._plan_stage_complete_payload(),
            stage=Stage.PLAN,
        )

        self._invoke_stop(worktree, session_id="sfref-2458-plan-advance-uuid")

        assert self._reload_task().stage == Stage.IMPL
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        events = read_events(
            consumer="t2458-plan-advance",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert [e.payload["session_id"] for e in events] == [session.id]
        assert daemon.stop_calls == ["sfref-2458-plan-advance"]

    def test_signal_stop_emit_cli_shipped_completes_finalize_row(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2458 test 1b: a staged terminal ``shipped`` result completes the row.

        Every other emit_cli case here is non-terminal (``stage_complete``) or
        a park/refusal; the ticket's own incidents (a ``shipped`` FINALIZE
        session stuck 35 minutes, comment 1) and comment 2's acceptance bar
        both name a plain terminal completion explicitly, and this is the
        first test to route one through the Stop hook.
        """
        from cw.models import QueueItemStatus

        worktree, session, daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "shipped",
            payload={**_valid_payload(), "ticket_id": self.SEED_TICKET_ID},
            stage=Stage.FINALIZE,
        )

        self._invoke_stop(worktree, session_id="sfref-2458-shipped-uuid")

        assert self._reload_task().status == QueueItemStatus.COMPLETED
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        events = read_events(
            consumer="t2458-shipped",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert [e.payload["session_id"] for e in events] == [session.id]
        assert daemon.stop_calls == ["sfref-2458-shipped"]

    def test_signal_stop_emit_cli_premises_pending_verification_parks_plan_parked(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2458 test 2: a staged pause status parks the row BLOCKED_ON_USER.

        The emit_cli twin of
        ``test_signal_stop_premises_pending_v2_marks_task_blocked_on_user``.
        """
        from cw.models import QueueItemStatus

        worktree, session, _daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "premises",
            payload=_sentinel_payload(
                _SENTINEL_316_PREMISES_PENDING_V2, schema_version=4
            ),
            stage=Stage.PLAN,
        )

        self._invoke_stop(worktree, session_id="sfref-2458-premises-uuid")

        assert self._reload_task().status == QueueItemStatus.BLOCKED_ON_USER
        assert self._attention_statuses("t2458-premises") == ["plan_parked"]
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED

    def test_signal_stop_emit_cli_wins_over_failed_then_retried_transcript_frames(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2458 test 4: the staged emit wins over a failed-then-retried pair.

        The transcript carries a validation-failed frame followed by a valid
        ``no_op`` retry; either would route the row somewhere other than the
        staged ``premises_pending_verification`` (PENDING re-queue or
        COMPLETED). BLOCKED_ON_USER is only reachable from ``last_result``.
        """
        from cw.models import QueueItemStatus

        worktree, session, _daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "retried",
            payload=_sentinel_payload(
                _SENTINEL_316_PREMISES_PENDING_V2, schema_version=4
            ),
            stage=Stage.PLAN,
        )
        claude_session_id = "sfref-2458-retried-uuid"
        _write_transcript_records(
            tmp_path / "fake-home-2458-retried",
            worktree,
            [
                _ul_record(_SENTINEL_251_VALIDATION_FAILED),
                _ul_record(_SENTINEL_251_NO_OP),
            ],
            filename=f"{claude_session_id}.jsonl",
        )

        self._invoke_stop(worktree, session_id=claude_session_id)

        assert self._reload_task().status == QueueItemStatus.BLOCKED_ON_USER
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.last_result is not None
        assert updated.last_result["status"] == "premises_pending_verification"
        assert updated.last_result_source == LastResultSource.EMIT_CLI

    def test_signal_stop_defers_forever_when_nothing_staged_and_bg_tasks_never_drain(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2458 test 5: nothing staged + pending background work -> silent defer.

        The genuine mid-subagent-wait case the ``background_tasks`` guard was
        always for: no ``cw result emit`` has run, so the lock-free peek finds
        nothing and the hook mutates nothing but the spawn-stamp snapshot.

        Also #2458: the peek must answer from the cheap per-worktree
        cw-context.json flag alone -- never by loading the fleet-wide
        sessions.json -- so this is also the regression guard on that cost.
        """
        from cw.models import QueueItemStatus

        worktree, session, daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "nothing-staged",
            payload={},
            stage=Stage.PLAN,
        )
        state = load_state()
        target = next(s for s in state.sessions if s.id == session.id)
        target.last_result = None
        target.last_result_source = None
        save_state(state)
        # _emit_case stamps staged_emit_result unconditionally (payload={} was
        # still "staged" at that point); clear it back to match the
        # last_result wipe above, so the peek's flag agrees with session
        # state for this "nothing staged" fixture.
        context_path = worktree / ".claude" / "cw-context.json"
        context = json.loads(context_path.read_text())
        context[STAGED_EMIT_RESULT_KEY] = False
        context_path.write_text(json.dumps(context))
        pre_snapshot = target.model_dump()

        load_state_call_count = 0
        real_load_state = load_state

        def _counting_load_state() -> CwState:
            nonlocal load_state_call_count
            load_state_call_count += 1
            return real_load_state()

        monkeypatch.setattr("cw.cli.stop_hook.locked.load_state", _counting_load_state)

        self._invoke_stop(
            worktree,
            session_id="sfref-2458-nothing-staged-uuid",
            background_tasks=[{"id": "task-1", "description": "Plan subagent running"}],
        )

        # #2458: nothing staged -> the lock-free peek must resolve from the
        # cw-context.json flag alone; it must never fall through to a
        # fleet-wide sessions.json load to answer "is anything staged".
        # #4034/#4595: the one lockless read is the session snapshot taken
        # before the peek (foreign-hook check, early-return record); the peek
        # itself reads none.
        assert load_state_call_count == 1

        post = next(s for s in load_state().sessions if s.id == session.id)
        assert post.model_dump() == pre_snapshot
        assert self._reload_task().status == QueueItemStatus.RUNNING
        # #4034: the only event is the non-paging early-return audit record.
        assert [
            (e.type.value, e.payload["reason"])
            for e in read_events(consumer="t2458-nothing-staged")
        ] == [("session.stop_hook_early_return", "background_tasks_pending")]
        assert daemon.stop_calls == []
        context = json.loads((worktree / ".claude" / "cw-context.json").read_text())
        assert context["agent_spawn_stamp"]["unresolved_count"] == 1

    def test_signal_stop_routes_staged_emit_cli_result_before_bg_tasks_defer(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2458 test 6: a staged result is routed even mid-background-task.

        The TASK advances on this very Stop; only the SESSION's own
        completion (``SESSION_COMPLETED`` + daemon stop) waits for the
        background work to drain, so the in-flight subagent is not orphaned
        (#151).
        """
        worktree, session, daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "bg-routed",
            payload=self._plan_stage_complete_payload(),
            stage=Stage.PLAN,
        )

        self._invoke_stop(
            worktree,
            session_id="sfref-2458-bg-routed-uuid",
            background_tasks=[
                {"id": "bg-1", "description": "trailing finalize subagent"}
            ],
        )

        assert self._reload_task().stage == Stage.IMPL
        events = read_events(
            consumer="t2458-bg-routed",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert events == []
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.ACTIVE
        assert daemon.stop_calls == []
        context = json.loads((worktree / ".claude" / "cw-context.json").read_text())
        assert context["agent_spawn_stamp"]["unresolved_count"] == 1

    def test_signal_stop_routed_partial_route_clears_staged_flag_no_race_miss_on_replay(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Round-2 fix: a routed ``complete_session=False`` partial route must
        not re-derive its already-consumed sentinel on a later Stop.

        Left uncleared, the staged-emit-result peek flag stays True after the
        first (successful) route above, so a second Stop firing while
        ``background_tasks`` is still non-empty re-parses the same stale
        ``last_result``, re-calls ``_apply_sentinel_to_task``, no longer finds
        the (already-advanced) row under this session, and logs a spurious
        ``sentinel_race_miss_detected`` / ``SENTINEL_RACE_MISS`` event -- even
        though nothing actually raced. This is the twin of
        ``test_signal_stop_routes_staged_emit_cli_result_before_bg_tasks_defer``
        with a second Stop fired on top.
        """
        worktree, session, daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "bg-routed-replay",
            payload=self._plan_stage_complete_payload(),
            stage=Stage.PLAN,
        )
        claude_session_id = "sfref-2458-bg-routed-replay-uuid"
        bg_tasks = [{"id": "bg-1", "description": "trailing finalize subagent"}]

        self._invoke_stop(
            worktree, session_id=claude_session_id, background_tasks=bg_tasks
        )

        assert self._reload_task().stage == Stage.IMPL
        context = json.loads((worktree / ".claude" / "cw-context.json").read_text())
        assert STAGED_EMIT_RESULT_KEY not in context

        self._invoke_stop(
            worktree, session_id=claude_session_id, background_tasks=bg_tasks
        )

        # Second fire must be a pure no-op: no re-mutation of the already
        # advanced row, no daemon stop, no spurious race-miss event.
        assert self._reload_task().stage == Stage.IMPL
        assert (
            read_events(
                consumer="t2458-bg-routed-replay",
                event_types=[OrchestratorEventType.SENTINEL_RACE_MISS],
            )
            == []
        )
        assert (
            read_events(
                consumer="t2458-bg-routed-replay-completed",
                event_types=[OrchestratorEventType.SESSION_COMPLETED],
            )
            == []
        )
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.ACTIVE
        assert daemon.stop_calls == []

    def test_signal_stop_partial_route_drained_second_stop_completes_once_no_reroute(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Fix cycle 4 Action 1, test 1: a genuine drained second Stop must
        not re-route the already-consumed sentinel.

        Unlike ``test_signal_stop_routed_partial_route_clears_staged_flag_
        no_race_miss_on_replay`` above (both Stops keep ``background_tasks``
        non-empty, so the second never even re-enters
        ``_resolve_and_complete_headless_session`` -- the lock-free peek flag
        alone short-circuits it), this fires the second Stop with
        ``background_tasks=[]``: ``complete_session`` flips True, bypassing
        that peek fast path entirely and re-entering the emit-precedence
        routing logic for real. Advance class (``stage_complete``): the task
        row and daemon-stop count must show exactly one route/completion.

        Fix cycle 5, Action 4 (Test Reviewer, empirically verified): unlike
        its ``no_race_miss_for_shipped``/``single_park_attention`` siblings
        below, this specific advance/``stage_complete`` class stays green
        even with the round-4 ``_stamp_sentinel_partial_route_consumed``
        call disabled -- ``_apply_sentinel_to_task``'s own idempotent
        handling of an already-advanced (now-not-RUNNING-at-this-session's
        original stage) row happens to absorb the re-derived route as a
        silent no-op on its own, coincidentally, not because the round-4 fix
        pinned it. This test still documents and locks in the desired
        end-to-end behavior (exactly one route/completion) -- it just does
        not, by itself, prove the round-4 mechanism is what produces it for
        this class. The siblings below carry that proof for the terminal and
        park classes.
        """
        worktree, session, daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "bg-routed-drain",
            payload=self._plan_stage_complete_payload(),
            stage=Stage.PLAN,
        )
        claude_session_id = "sfref-2458-bg-routed-drain-uuid"
        bg_tasks = [{"id": "bg-1", "description": "trailing finalize subagent"}]

        self._invoke_stop(
            worktree, session_id=claude_session_id, background_tasks=bg_tasks
        )
        assert self._reload_task().stage == Stage.IMPL
        after_first = self._reload_task().model_dump()

        self._invoke_stop(worktree, session_id=claude_session_id, background_tasks=[])

        assert self._reload_task().model_dump() == after_first
        completed_events = read_events(
            consumer="t2458-bg-routed-drain-completed",
            event_types=[OrchestratorEventType.SESSION_COMPLETED],
        )
        assert len(completed_events) == 1
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        assert daemon.stop_calls == ["sfref-2458-bg-routed-drain"]

    def test_signal_stop_partial_route_drained_second_stop_no_race_miss_for_shipped(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Fix cycle 4 Action 1, test 2: terminal class (``shipped``) must not
        fire a spurious SENTINEL_RACE_MISS on a drained second Stop.

        The first partial route lands the row COMPLETED (out of RUNNING), so
        an un-fixed second Stop's re-derived route finds no RUNNING/parked
        match under this session, misclassifies it as a race, and fires
        SENTINEL_RACE_MISS even though nothing actually raced.
        """
        from cw.models import QueueItemStatus

        worktree, session, daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "bg-shipped-drain",
            payload={**_valid_payload(), "ticket_id": self.SEED_TICKET_ID},
            stage=Stage.FINALIZE,
        )
        claude_session_id = "sfref-2458-bg-shipped-drain-uuid"
        bg_tasks = [{"id": "bg-1", "description": "trailing finalize subagent"}]

        self._invoke_stop(
            worktree, session_id=claude_session_id, background_tasks=bg_tasks
        )
        assert self._reload_task().status == QueueItemStatus.COMPLETED

        self._invoke_stop(worktree, session_id=claude_session_id, background_tasks=[])

        assert (
            read_events(
                consumer="t2458-bg-shipped-drain",
                event_types=[OrchestratorEventType.SENTINEL_RACE_MISS],
            )
            == []
        )
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED
        assert daemon.stop_calls == ["sfref-2458-bg-shipped-drain"]

    def test_signal_stop_partial_route_drained_second_stop_reports_late_sentinel_rescue(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Fix cycle 5, Action 2 (round-6 coverage gap): a #918 late-sentinel
        rescue made by the ``complete_session=False`` partial route must still
        surface on the eventual ``SESSION_COMPLETED`` payload.

        The drained second Stop takes the ``already_routed`` short-circuit and
        never re-derives the route, so ``rescued`` can only reach the payload
        via ``_restore_staged_route_outcome`` reading the outcome the first
        Stop stamped. Left unrestored it defaults to False and the rescue is
        silently dropped.
        """
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import QueueItemStatus

        worktree, session, _daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "bg-rescue-drain",
            payload=self._plan_stage_complete_payload(),
            stage=Stage.PLAN,
        )
        # Idle-park the row the way the #918 recurrence leaves it:
        # BLOCKED_ON_USER, session_id retained.
        store = load_dev_queue()
        parked = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        parked.status = QueueItemStatus.BLOCKED_ON_USER
        save_dev_queue(store)
        claude_session_id = "sfref-2458-bg-rescue-drain-uuid"
        bg_tasks = [{"id": "bg-1", "description": "trailing finalize subagent"}]

        self._invoke_stop(
            worktree, session_id=claude_session_id, background_tasks=bg_tasks
        )
        assert self._reload_task().stage == Stage.IMPL

        self._invoke_stop(worktree, session_id=claude_session_id, background_tasks=[])

        payload = self._session_completed_payload("t2458-bg-rescue-drain-completed")
        assert payload["rescued"] is True
        assert payload["rescue_reason"] == "late_sentinel"
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED

    def test_signal_stop_partial_route_drained_second_stop_single_park_attention(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Fix cycle 4 Action 1, test 3: park class must not re-page or reset
        the escalation latch on a drained second Stop.

        A parked (BLOCKED_ON_USER) task retains its session_id by design
        (#918 rescue), so an un-fixed second Stop's re-derived route
        re-matches it and re-parks -- firing a second ``plan_parked``
        SESSION_NEEDS_ATTENTION and, per ``transition_task_status``'s
        unconditional latch clear, resetting whatever
        ``escalation_parked_at``/``escalation_fired_at`` the escalation sweep
        stamped in between the two Stops.
        """
        from datetime import datetime as _dt

        from cw.dev_queue import load_dev_queue, save_dev_queue

        worktree, session, _daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "bg-premises-drain",
            payload=_sentinel_payload(
                _SENTINEL_316_PREMISES_PENDING_V2, schema_version=4
            ),
            stage=Stage.PLAN,
        )
        claude_session_id = "sfref-2458-bg-premises-drain-uuid"
        bg_tasks = [{"id": "bg-1", "description": "trailing finalize subagent"}]

        self._invoke_stop(
            worktree, session_id=claude_session_id, background_tasks=bg_tasks
        )
        assert self._attention_statuses("t2458-bg-premises-drain") == ["plan_parked"]

        # Simulate the escalation sweep stamping the latch between the two
        # Stops -- the field an un-fixed second route would silently reset.
        parked_at = _dt(2026, 1, 1, 0, 5, 30, tzinfo=UTC)
        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == self.SEED_TICKET_ID)
        task.escalation_parked_at = parked_at
        task.escalation_fired_at = parked_at
        save_dev_queue(store)

        self._invoke_stop(worktree, session_id=claude_session_id, background_tasks=[])

        assert self._attention_statuses("t2458-bg-premises-drain") == ["plan_parked"]
        reloaded = self._reload_task()
        assert reloaded.escalation_parked_at == parked_at
        assert reloaded.escalation_fired_at == parked_at
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.COMPLETED

    def test_signal_stop_stage_mismatch_bail_bg_pending_no_replay_refire(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Fix cycle 5, Action 1, test 1: a #1031 stage-mismatch bail with
        ``background_tasks`` still pending must not re-fire
        ``SENTINEL_STAGE_MISMATCH`` on a second Stop.

        Twin of
        ``test_signal_stop_stage_mismatch_refusal_does_not_fire_sentinel_unroutable``
        with ``background_tasks`` non-empty and a second Stop fired on top --
        same shape as
        ``test_signal_stop_routed_partial_route_clears_staged_flag_no_race_miss_on_replay``
        but for the stage-mismatch bail instead of the accepted-route exit.
        Left uncleared, the staged-emit-result peek flag stays True after the
        first (refused) route above, so a second Stop firing while
        ``background_tasks`` is still non-empty re-enters
        ``_resolve_and_complete_headless_session``, re-derives the same
        staged ``last_result``, and re-calls ``_apply_sentinel_to_task``,
        which unconditionally re-fires ``SENTINEL_STAGE_MISMATCH`` a second
        time even though nothing new happened.
        """
        worktree, _session, _daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "mismatch-replay",
            payload=_sentinel_payload(_SENTINEL_918_STAGE_COMPLETE),
            # The row already advanced past IMPL (#986 shape).
            stage=Stage.REVIEW,
        )
        claude_session_id = "sfref-2458-mismatch-replay-uuid"
        bg_tasks = [{"id": "bg-1", "description": "trailing finalize subagent"}]

        self._invoke_stop(
            worktree, session_id=claude_session_id, background_tasks=bg_tasks
        )
        context = json.loads((worktree / ".claude" / "cw-context.json").read_text())
        assert STAGED_EMIT_RESULT_KEY not in context

        self._invoke_stop(
            worktree, session_id=claude_session_id, background_tasks=bg_tasks
        )

        mismatches = read_events(
            consumer="t2458-mismatch-replay",
            event_types=[OrchestratorEventType.SENTINEL_STAGE_MISMATCH],
        )
        assert len(mismatches) == 1
        assert "sentinel_unroutable" not in self._attention_statuses(
            "t2458-mismatch-replay-att"
        )
        assert self._reload_task().stage == Stage.REVIEW

    def test_signal_stop_no_sentinel_bail_bg_pending_no_replay_refire(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Fix cycle 5, Action 1, test 2: an unreconstructable staged result
        with no transcript fallback, ``background_tasks`` still pending, must
        page ``sentinel_unroutable`` exactly once across two Stops.

        Twin of ``test_signal_stop_sentinel_unroutable_logs_and_pages`` with
        ``background_tasks`` non-empty and a second Stop fired on top. Left
        uncleared, the staged-emit-result peek flag stays True after the
        first bail above, so a second Stop firing while ``background_tasks``
        is still non-empty re-enters ``_resolve_and_complete_headless_
        session``, re-fails the same reconstruction and transcript parse, and
        re-pages ``SESSION_NEEDS_ATTENTION(paused_status=sentinel_unroutable)``
        a second time even though nothing new happened.
        """
        from cw.models import QueueItemStatus

        worktree, session, daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "unroutable-replay",
            payload={"status": "blocked"},
            stage=Stage.PLAN,
        )
        claude_session_id = "sfref-2458-unroutable-replay-uuid"
        _write_transcript_records(
            tmp_path / "fake-home-2458-unroutable-replay",
            worktree,
            [_ul_record("No sentinel here, just prose.")],
            filename=f"{claude_session_id}.jsonl",
        )
        bg_tasks = [{"id": "bg-1", "description": "trailing finalize subagent"}]

        self._invoke_stop(
            worktree, session_id=claude_session_id, background_tasks=bg_tasks
        )
        context = json.loads((worktree / ".claude" / "cw-context.json").read_text())
        assert STAGED_EMIT_RESULT_KEY not in context

        self._invoke_stop(
            worktree, session_id=claude_session_id, background_tasks=bg_tasks
        )

        attention = read_events(
            consumer="t2458-unroutable-replay",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert [e.payload["paused_status"] for e in attention] == [
            "sentinel_unroutable"
        ]
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.ACTIVE
        task = self._reload_task()
        assert task.status == QueueItemStatus.RUNNING
        assert daemon.stop_calls == []

    def test_signal_stop_landed_terminal_blocked_stops_daemon_with_bg_tasks_pending(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2458 test 7: a staged BlockedResult landing FAILED stops the daemon.

        The emit_cli twin of
        ``test_signal_stop_unrecognized_reason_marks_failed_and_stops_daemon``
        with ``background_tasks`` still pending: the catch-all lands the row
        terminal at the attempt cap, which makes the worker provably leaked
        whatever it thinks it is still waiting on.
        """
        from cw.models import QueueItemStatus
        from cw.reconcile import _VALIDATION_FAILED_MAX_ATTEMPTS

        worktree, session, daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "catchall",
            payload={
                "status": "blocked",
                "blocker": {
                    "stage": "unknown",
                    "reason": "unknown_reason_xyz",
                    "details": "parser-synthesized blocker",
                },
            },
            stage=Stage.PLAN,
            attempts=_VALIDATION_FAILED_MAX_ATTEMPTS,
        )

        self._invoke_stop(
            worktree,
            session_id="sfref-2458-catchall-uuid",
            background_tasks=[{"id": "bg-1", "description": "still running"}],
        )

        task = self._reload_task()
        assert task.status == QueueItemStatus.FAILED
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status != SessionStatus.COMPLETED
        assert daemon.stop_calls == ["sfref-2458-catchall"]

    def test_signal_stop_sentinel_unroutable_logs_and_pages(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """#2458 test 8: an unreconstructable staged result with no transcript
        fallback logs a WARNING and pages ``sentinel_unroutable``.

        Signal-only: the session stays ACTIVE and the row RUNNING, so the
        idle-sweep backstop (or a later Stop) is still free to route it.
        """
        from cw.models import QueueItemStatus

        worktree, session, daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "unroutable",
            payload={"status": "blocked"},
            stage=Stage.PLAN,
        )
        claude_session_id = "sfref-2458-unroutable-uuid"
        _write_transcript_records(
            tmp_path / "fake-home-2458-unroutable",
            worktree,
            [_ul_record("No sentinel here, just prose.")],
            filename=f"{claude_session_id}.jsonl",
        )

        with caplog.at_level("WARNING", logger="cw.cli.stop_hook"):
            self._invoke_stop(worktree, session_id=claude_session_id)

        messages = [
            r.getMessage()
            for r in caplog.records
            if r.name == "cw.cli.stop_hook"
            and r.getMessage().startswith("sentinel_unroutable:")
        ]
        assert len(messages) == 1
        assert session.id in messages[0]
        assert f"ticket={self.SEED_TICKET_ID}" in messages[0]
        assert "last_result_source=emit_cli" in messages[0]
        attention = read_events(
            consumer="t2458-unroutable",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert [e.payload["paused_status"] for e in attention] == [
            "sentinel_unroutable"
        ]
        assert attention[0].payload["session_id"] == session.id
        assert attention[0].payload["ticket_id"] == self.SEED_TICKET_ID
        assert attention[0].correlation_id == self.SEED_TICKET_ID
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.ACTIVE
        task = self._reload_task()
        assert task.status == QueueItemStatus.RUNNING
        assert task.disposition is None
        assert daemon.stop_calls == []

    def test_signal_stop_stage_mismatch_refusal_does_not_fire_sentinel_unroutable(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2458 test 9: a #1031 stage-mismatch refusal already has its own
        event, so it must not also page ``sentinel_unroutable``."""
        worktree, _session, _daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "mismatch",
            payload=_sentinel_payload(_SENTINEL_918_STAGE_COMPLETE),
            # The row already advanced past IMPL (#986 shape).
            stage=Stage.REVIEW,
        )

        self._invoke_stop(worktree, session_id="sfref-2458-mismatch-uuid")

        mismatches = read_events(
            consumer="t2458-mismatch",
            event_types=[OrchestratorEventType.SENTINEL_STAGE_MISMATCH],
        )
        assert len(mismatches) == 1
        assert "sentinel_unroutable" not in self._attention_statuses(
            "t2458-mismatch-att"
        )
        assert self._reload_task().stage == Stage.REVIEW

    def test_signal_stop_abandoned_exit_park_suppresses_sentinel_unroutable_attention(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2458 test 10: the #2135 park pages once, not twice.

        A malformed staged emit_cli result falls through to the transcript,
        which has no sentinel; the armed park then fires on the worker's
        marker. Its own ``stopped_without_sentinel`` page is the only one.
        """
        from cw.models import QueueItemStatus

        session, worktree, _daemon = self._seed_park_case(
            tmp_path, monkeypatch, "unroutable-park", _PARK_BENIGN_RECORDS
        )
        self._stage_emit_cli_result(session.id, {"status": "blocked"})

        self._invoke_stop(worktree)

        assert self._reload_task().status == QueueItemStatus.BLOCKED_ON_USER
        assert self._attention_statuses("t2458-park") == ["stopped_without_sentinel"]

    def test_signal_stop_sentinel_unroutable_pages_once_across_repeat_drained_stops(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2458 fix cycle 6: a repeat bg_count==0 Stop landing on the same
        still-unroutable bail must not re-page ``sentinel_unroutable``.

        ``test_signal_stop_sentinel_unroutable_logs_and_pages`` above pins a
        single Stop paging once. The bug this fix closes is specific to a
        *second* Stop with ``background_tasks`` empty both times (the
        drained-transition shape): round 5's fix
        (``_maybe_clear_staged_emit_result``) only clears the *ephemeral*
        cw-context.json peek flag that gates ``signal_stop``'s bg_count>0
        fast path -- a bg_count==0 Stop never consults that flag at all and
        unconditionally re-enters ``_resolve_and_complete_headless_session``,
        which re-derives the identical bail (reconstruction still fails,
        the transcript still carries no sentinel) every single time. Without
        this cycle's ``_SENTINEL_UNROUTABLE_PAGED_KEY`` dedup stamp on
        ``session.last_result``, this second Stop would page a second,
        spurious ``SESSION_NEEDS_ATTENTION(paused_status=sentinel_unroutable)``.
        """
        from cw.models import QueueItemStatus

        worktree, session, daemon = self._emit_case(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "unroutable-repeat",
            payload={"status": "blocked"},
            stage=Stage.PLAN,
        )
        claude_session_id = "sfref-2458-unroutable-repeat-uuid"
        _write_transcript_records(
            tmp_path / "fake-home-2458-unroutable-repeat",
            worktree,
            [_ul_record("No sentinel here, just prose.")],
            filename=f"{claude_session_id}.jsonl",
        )

        self._invoke_stop(worktree, session_id=claude_session_id)
        self._invoke_stop(worktree, session_id=claude_session_id)

        attention = self._attention_statuses("t2458-unroutable-repeat")
        assert attention == ["sentinel_unroutable"]
        updated = next(s for s in load_state().sessions if s.id == session.id)
        assert updated.status == SessionStatus.ACTIVE
        assert self._reload_task().status == QueueItemStatus.RUNNING
        assert daemon.stop_calls == []


class TestHarvestLastResultThroughDoor:
    """Direct tests for _harvest_last_result_through_door (RFC 0012 A1, #1457).

    Covers the best-effort exception-swallow path: a door-side validation,
    session-not-found, or audit-inbox failure must never propagate out of the
    Stop hook.
    """

    def test_swallows_emit_validation_error(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from cw.auto_dev_result import AutoDevResult
        from cw.cli.stop_hook import _harvest_last_result_through_door
        from cw.exceptions import EmitValidationError

        sentinel = AutoDevResult.model_validate(_valid_payload())

        def _raise(*_args: object, **_kwargs: object) -> None:
            msg = "boom"
            raise EmitValidationError(msg, errors=["status: bad"])

        monkeypatch.setattr("cw.cli.stop_hook.sentinel.emit_result_locked", _raise)

        with caplog.at_level("WARNING"):
            _harvest_last_result_through_door("sess-does-not-matter", sentinel)

        assert any("rejected by door" in r.getMessage() for r in caplog.records)

    def test_swallows_emit_session_not_found_error(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from cw.auto_dev_result import AutoDevResult
        from cw.cli.stop_hook import _harvest_last_result_through_door
        from cw.exceptions import EmitSessionNotFoundError

        sentinel = AutoDevResult.model_validate(_valid_payload())

        def _raise(*_args: object, **_kwargs: object) -> None:
            msg = "not found"
            raise EmitSessionNotFoundError(msg, session_id="ghost-session")

        monkeypatch.setattr("cw.cli.stop_hook.sentinel.emit_result_locked", _raise)

        with caplog.at_level("WARNING"):
            _harvest_last_result_through_door("ghost-session", sentinel)

        assert any("rejected by door" in r.getMessage() for r in caplog.records)

    def test_swallows_state_write_oserror(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The door's own state read/write ``OSError`` must not block the exit."""
        from cw.auto_dev_result import AutoDevResult
        from cw.cli.stop_hook import _harvest_last_result_through_door

        sentinel = AutoDevResult.model_validate(_valid_payload())

        def _raise(*_args: object, **_kwargs: object) -> None:
            message = "state file unwritable"
            raise OSError(message)

        monkeypatch.setattr("cw.cli.stop_hook.sentinel.emit_result_locked", _raise)

        with caplog.at_level("WARNING"):
            _harvest_last_result_through_door("sess-state-error", sentinel)

        assert any("state read/write failed" in r.getMessage() for r in caplog.records)

    def test_real_door_state_save_failure_with_broken_audit_is_logged_not_raised(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Through the REAL door (#2465): with the audit inbox broken, a
        ``save_state`` failure is not swallowed by the audit fail-open; the
        hook's handler logs it as a state read/write failure and exits."""
        from cw.auto_dev_result import AutoDevResult
        from cw.cli.stop_hook import _harvest_last_result_through_door

        _seed_daemon_session(tmp_path, tmp_config_dir, session_id="harvest02")
        attempts = _fail_audit_append(monkeypatch)

        def _raise_save(*_args: object, **_kwargs: object) -> None:
            message = "state file unwritable"
            raise OSError(message)

        monkeypatch.setattr("cw.result.save_state", _raise_save)
        sentinel = AutoDevResult.model_validate(_valid_payload())

        with caplog.at_level("WARNING"):
            _harvest_last_result_through_door("harvest02", sentinel)

        assert attempts == [OrchestratorEventType.SESSION_RESULT_EMITTED]
        assert any("state read/write failed" in r.getMessage() for r in caplog.records)
        assert any("state file unwritable" in r.getMessage() for r in caplog.records)
        sess = next(s for s in load_state().sessions if s.id == "harvest02")
        assert sess.last_result is None

    def test_audit_append_failure_still_persists_harvested_result(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Through the real door (#2465): a broken audit inbox is logged by the
        door, not the hook's state-write handler, and the harvested result is
        still persisted."""
        from cw.auto_dev_result import AutoDevResult
        from cw.cli.stop_hook import _harvest_last_result_through_door

        _seed_daemon_session(tmp_path, tmp_config_dir, session_id="harvest01")
        attempts = _fail_audit_append(monkeypatch)
        sentinel = AutoDevResult.model_validate(_valid_payload())

        with caplog.at_level("WARNING"):
            _harvest_last_result_through_door("harvest01", sentinel)

        sess = next(s for s in load_state().sessions if s.id == "harvest01")
        assert sess.last_result is not None
        assert sess.last_result["status"] == "shipped"
        assert sess.last_result_source == LastResultSource.STOP_HOOK_HARVEST
        assert attempts == [OrchestratorEventType.SESSION_RESULT_EMITTED]
        assert _audit_failure_logged(
            caplog,
            session_id="harvest01",
            source="stop_hook_harvest",
            status="shipped",
        )
        assert not any(
            "state read/write failed" in r.getMessage() for r in caplog.records
        )


class TestSentinelPresentInTranscript:
    """Direct tests for the real _sentinel_present_in_transcript helper.

    Earlier tests mocked this helper to keep TestSignalStop tightly scoped,
    which let the original implementation ship with a bug: it ran
    ``extract_block`` against the raw JSONL file text, but Claude transcripts
    JSON-encode each ``message.content[].text`` field — so the sentinel's
    newlines appear as the literal two-character sequence ``\\n``, and
    ``extract_block`` (which expects real newlines) misses every real run.

    These tests exercise the helper end-to-end against transcripts shaped
    the way Claude actually writes them, so the regression cannot recur.
    See GitHub issue #176 Layer 1.
    """

    @staticmethod
    def _write_ticket_context(worktree: Path, ticket_id: str) -> None:
        """Seed the worktree's cw-context.json with the task's ticket identity.

        The transcript scan fails closed without an expected ticket identity
        (#2515), and direct callers read it from this file.
        """
        claude_dir = worktree / ".claude"
        claude_dir.mkdir(parents=True, exist_ok=True)
        (claude_dir / "cw-context.json").write_text(
            json.dumps({"ticket_id": ticket_id})
        )

    def test_returns_true_when_sentinel_embedded_in_jsonl_assistant_text(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Real failure mode: sentinel JSON-escaped inside an assistant text block.

        Regression for issue #176 — the original helper read the file as
        raw text and missed sentinels whose newlines had been encoded as
        ``\\n``. Decoding each assistant text block before scanning fixes it.
        """
        from cw.cli._sentinels import _sentinel_present_in_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-170"
        worktree.mkdir(parents=True)
        self._write_ticket_context(worktree, "170")
        sentinel_text = (
            "Comment posted. Emitting result.\n\n"
            "```\n"
            "<<<AUTO_DEV_RESULT\n"
            '{"schema_version": 2, "ticket_id": "170", "status": "shipped"}\n'
            "AUTO_DEV_RESULT>>>\n"
            "```\n"
        )
        _write_stop_hook_transcript(
            fake_home, worktree, "uuid-with-sentinel", sentinel_text
        )

        assert _sentinel_present_in_transcript(str(worktree), "uuid-with-sentinel")

    def test_returns_true_when_sentinel_in_bash_tool_result(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Sentinel emitted via ``cat <<EOF`` lands in a tool_result block (#731).

        The worker prints the frame to stdout with Bash; it appears in a
        tool_result block (user-role record), not assistant text. signal_stop
        must still detect it, else last_result stays null and the stage stalls.
        """
        from cw.cli._sentinels import _sentinel_present_in_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-731"
        worktree.mkdir(parents=True)
        self._write_ticket_context(worktree, "731")
        frame = (
            "<<<AUTO_DEV_RESULT\n"
            '{"schema_version": 2, "ticket_id": "731", "status": "shipped"}\n'
            "AUTO_DEV_RESULT>>>\n"
        )
        encoded = str(worktree).replace("/", "-").replace(".", "-")
        project_dir = fake_home / ".claude" / "projects" / encoded
        project_dir.mkdir(parents=True, exist_ok=True)
        records = [
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Emitting the sentinel."},
                        {
                            "type": "tool_use",
                            "name": "Bash",
                            "input": {"command": f"cat <<'EOF'\n{frame}EOF"},
                        },
                    ],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "content": frame}],
                },
            },
        ]
        (project_dir / "uuid-toolresult.jsonl").write_text(
            "\n".join(json.dumps(r) for r in records) + "\n"
        )

        assert _sentinel_present_in_transcript(str(worktree), "uuid-toolresult")

    def test_returns_false_when_no_sentinel(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.cli._sentinels import _sentinel_present_in_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-200"
        worktree.mkdir(parents=True)
        _write_stop_hook_transcript(
            fake_home, worktree, "uuid-empty", "Plain status update, no sentinel here."
        )

        assert not _sentinel_present_in_transcript(str(worktree), "uuid-empty")

    def test_returns_false_when_transcript_missing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.cli._sentinels import _sentinel_present_in_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        worktree = tmp_path / "wt" / "auto-dev-201"
        worktree.mkdir(parents=True)

        assert not _sentinel_present_in_transcript(str(worktree), "missing-uuid")

    def test_returns_false_when_session_id_is_none(
        self,
        tmp_path: Path,
    ) -> None:
        from cw.cli._sentinels import _sentinel_present_in_transcript

        assert not _sentinel_present_in_transcript(str(tmp_path), None)

    def test_skips_non_assistant_records(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A sentinel string buried in a user/system event must not count.

        Only the assistant's own output counts as a real sentinel emission.
        """
        from cw.cli._sentinels import _sentinel_present_in_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        worktree = tmp_path / "wt" / "auto-dev-202"
        worktree.mkdir(parents=True)
        encoded = str(worktree).replace("/", "-").replace(".", "-")
        project_dir = fake_home / ".claude" / "projects" / encoded
        project_dir.mkdir(parents=True)
        # Sentinel lives inside a user-typed text block — must not count.
        user_record = {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "<<<AUTO_DEV_RESULT\n"
                            '{"schema_version": 2, "status": "shipped"}\n'
                            "AUTO_DEV_RESULT>>>"
                        ),
                    }
                ],
            },
        }
        path = project_dir / "uuid-user-only.jsonl"
        path.write_text(json.dumps(user_record) + "\n")

        assert not _sentinel_present_in_transcript(str(worktree), "uuid-user-only")

    def test_tolerates_malformed_lines(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Bad JSON lines are skipped; subsequent valid lines still scanned."""
        from cw.cli._sentinels import _sentinel_present_in_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        worktree = tmp_path / "wt" / "auto-dev-203"
        worktree.mkdir(parents=True)
        self._write_ticket_context(worktree, "203")
        encoded = str(worktree).replace("/", "-").replace(".", "-")
        project_dir = fake_home / ".claude" / "projects" / encoded
        project_dir.mkdir(parents=True)
        valid_record = {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "<<<AUTO_DEV_RESULT\n"
                            '{"schema_version": 2, "status": "shipped"}\n'
                            "AUTO_DEV_RESULT>>>"
                        ),
                    }
                ],
            },
        }
        (project_dir / "uuid-mixed.jsonl").write_text(
            "not json at all\n"
            + json.dumps({"type": "system"})
            + "\n"
            + json.dumps(valid_record)
            + "\n"
        )

        assert _sentinel_present_in_transcript(str(worktree), "uuid-mixed")


# Real sentinel payloads preserved from the 2026-05-24 dogfood wave (see #225).
# Embedded inline so the regression tests survive worktree cleanup. Both blocks
# parse cleanly under the current invariants; their presence as fixtures locks
# in the round-trip through _parse_sentinel_from_transcript.
_SENTINEL_214_BLOCKED = (
    "<<<AUTO_DEV_RESULT\n"
    "{\n"
    '  "schema_version": 1,\n'
    '  "ticket_id": "214",\n'
    '  "status": "blocked",\n'
    '  "stage_reached": "stage1_plan",\n'
    '  "scope": {"tier": "small", "files": 0, "lines_estimate": 0, '
    '"lines_actual": null, "forbidden_touched": false},\n'
    '  "plan_source": "linear_existing",\n'
    '  "branch": null,\n'
    '  "worktree_path": null,\n'
    '  "fork_point_sha": null,\n'
    '  "commits": [],\n'
    '  "pr": null,\n'
    '  "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},\n'
    '  "health": {"lowest_agent_confidence": "HIGH", "any_incomplete_risk": false, '
    '"shortcuts": [], "recommendation": "EXIT_FOR_HUMAN_REVIEW", '
    '"downgrade_applied": false, "fix_loop_escalated": false},\n'
    '  "friction_highlights": [],\n'
    '  "blocker": {"stage": "stage1_plan", "reason": "agent_block", '
    '"details": "cross-repo scope"},\n'
    '  "next_actions": []\n'
    "}\n"
    "AUTO_DEV_RESULT>>>"
)

_SENTINEL_215_PLAN_PENDING = (
    "<<<AUTO_DEV_RESULT\n"
    "{\n"
    '  "schema_version": 2,\n'
    '  "ticket_id": "215",\n'
    '  "status": "plan_pending_approval",\n'
    '  "stage_reached": "stage1_plan",\n'
    '  "scope": {"tier": "large", "files": 11, "lines_estimate": 626, '
    '"lines_actual": null, "forbidden_touched": false},\n'
    '  "plan_source": "generated",\n'
    '  "branch": null,\n'
    '  "worktree_path": null,\n'
    '  "fork_point_sha": null,\n'
    '  "commits": [],\n'
    '  "pr": null,\n'
    '  "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},\n'
    '  "health": {"lowest_agent_confidence": "HIGH", "any_incomplete_risk": false, '
    '"shortcuts": [], "recommendation": "PROCEED", '
    '"downgrade_applied": false, "fix_loop_escalated": false},\n'
    '  "friction_highlights": [],\n'
    '  "blocker": null,\n'
    '  "next_actions": ["user_approve_plan"]\n'
    "}\n"
    "AUTO_DEV_RESULT>>>"
)

# Sentinel fixtures for GitHub issue #251 tests.  Same structural shape as
# the #214/#215 pairs above; ticket_id "137" matches TestSignalStop.SEED_TICKET_ID.
_SENTINEL_251_NO_OP = (
    "<<<AUTO_DEV_RESULT\n"
    "{\n"
    '  "schema_version": 2,\n'
    '  "ticket_id": "137",\n'
    '  "status": "no_op",\n'
    '  "stage_reached": "stage1_pre_flight",\n'
    '  "scope": {"tier": "small", "files": 0, "lines_estimate": 0, '
    '"lines_actual": null, "forbidden_touched": false},\n'
    '  "plan_source": "linear_existing",\n'
    '  "branch": null,\n'
    '  "worktree_path": null,\n'
    '  "fork_point_sha": null,\n'
    '  "commits": [],\n'
    '  "pr": null,\n'
    '  "review": {"must_fix_initial": 0, "should_fix": 0, '
    '"fix_cycles_used": 0},\n'
    '  "health": {"lowest_agent_confidence": "HIGH", '
    '"any_incomplete_risk": false, '
    '"shortcuts": [], "recommendation": "PROCEED", '
    '"downgrade_applied": false, "fix_loop_escalated": false},\n'
    '  "friction_highlights": [],\n'
    '  "blocker": null,\n'
    '  "next_actions": ["close_issue_as_completed"]\n'
    "}\n"
    "AUTO_DEV_RESULT>>>"
)

_SENTINEL_251_VALIDATION_FAILED = (
    # Valid JSON that fails Pydantic cross-field validation: status=shipped
    # requires pr non-null but pr is null here. Using pr=null instead of the
    # former wait_for_ci violation because parse_stdout now coerces missing
    # wait_for_ci on shipped sentinels (issue #417). The pr=null invariant has
    # no coerce path, so it still produces BlockedResult(reason="validation_failed").
    "<<<AUTO_DEV_RESULT\n"
    "{\n"
    '  "schema_version": 2,\n'
    '  "ticket_id": "137",\n'
    '  "status": "shipped",\n'
    '  "stage_reached": "stage5_post_create",\n'
    '  "scope": {"tier": "small", "files": 1, "lines_estimate": 10, '
    '"lines_actual": 5, "forbidden_touched": false},\n'
    '  "plan_source": "linear_existing",\n'
    '  "branch": "auto-dev/137",\n'
    '  "worktree_path": null,\n'
    '  "fork_point_sha": "abc123",\n'
    '  "commits": ["def456"],\n'
    '  "pr": null,\n'
    '  "review": {"must_fix_initial": 0, "should_fix": 0, '
    '"fix_cycles_used": 0},\n'
    '  "health": {"lowest_agent_confidence": "HIGH", '
    '"any_incomplete_risk": false, '
    '"shortcuts": [], "recommendation": "PROCEED", '
    '"downgrade_applied": false, "fix_loop_escalated": false},\n'
    '  "friction_highlights": [],\n'
    '  "blocker": null,\n'
    '  "next_actions": ["wait_for_ci"]\n'
    "}\n"
    "AUTO_DEV_RESULT>>>"
)

_SENTINEL_251_BLOCKED_RETRY = (
    "<<<AUTO_DEV_RESULT\n"
    "{\n"
    '  "schema_version": 2,\n'
    '  "ticket_id": "137",\n'
    '  "status": "blocked",\n'
    '  "stage_reached": "stage1_pre_flight",\n'
    '  "scope": {"tier": "small", "files": 0, "lines_estimate": 0, '
    '"lines_actual": null, "forbidden_touched": false},\n'
    '  "plan_source": "linear_existing",\n'
    '  "branch": null,\n'
    '  "worktree_path": null,\n'
    '  "fork_point_sha": null,\n'
    '  "commits": [],\n'
    '  "pr": null,\n'
    '  "review": {"must_fix_initial": 0, "should_fix": 0, '
    '"fix_cycles_used": 0},\n'
    '  "health": {"lowest_agent_confidence": "HIGH", '
    '"any_incomplete_risk": false, '
    '"shortcuts": [], "recommendation": "PROCEED", '
    '"downgrade_applied": false, "fix_loop_escalated": false},\n'
    '  "friction_highlights": [],\n'
    '  "blocker": {"stage": "pre_flight", '
    '"reason": "local_main_diverged_from_origin", '
    '"details": "local_main=abc, origin_main=def, ahead=1, behind=0", '
    '"retry_eligible": true, "retry_delay_seconds": null},\n'
    '  "next_actions": ["sync_local_main"]\n'
    "}\n"
    "AUTO_DEV_RESULT>>>"
)

_SENTINEL_285_SHIPPED = (
    # Valid shipped sentinel for ticket "137" used in issue #285 regression tests.
    "<<<AUTO_DEV_RESULT\n"
    "{\n"
    '  "schema_version": 2,\n'
    '  "ticket_id": "137",\n'
    '  "status": "shipped",\n'
    '  "stage_reached": "stage5_post_create",\n'
    '  "scope": {"tier": "small", "files": 2, "lines_estimate": 30, '
    '"lines_actual": 25, "forbidden_touched": false},\n'
    '  "plan_source": "linear_existing",\n'
    '  "branch": "auto-dev/137",\n'
    '  "worktree_path": null,\n'
    '  "fork_point_sha": "abc285",\n'
    '  "commits": ["def285"],\n'
    '  "pr": {"number": 285, '
    '"url": "https://github.com/foo/bar/pull/285", '
    '"auto_merge": true, "base": "main"},\n'
    '  "review": {"must_fix_initial": 0, "should_fix": 0, '
    '"fix_cycles_used": 0},\n'
    '  "health": {"lowest_agent_confidence": "HIGH", '
    '"any_incomplete_risk": false, '
    '"shortcuts": [], "recommendation": "PROCEED", '
    '"downgrade_applied": false, "fix_loop_escalated": false},\n'
    '  "friction_highlights": [],\n'
    '  "blocker": null,\n'
    '  "next_actions": ["wait_for_ci"]\n'
    "}\n"
    "AUTO_DEV_RESULT>>>"
)

_SENTINEL_251_BLOCKED_NO_RETRY = (
    "<<<AUTO_DEV_RESULT\n"
    "{\n"
    '  "schema_version": 2,\n'
    '  "ticket_id": "137",\n'
    '  "status": "blocked",\n'
    '  "stage_reached": "stage1_plan",\n'
    '  "scope": {"tier": "small", "files": 0, "lines_estimate": 0, '
    '"lines_actual": null, "forbidden_touched": false},\n'
    '  "plan_source": "linear_existing",\n'
    '  "branch": null,\n'
    '  "worktree_path": null,\n'
    '  "fork_point_sha": null,\n'
    '  "commits": [],\n'
    '  "pr": null,\n'
    '  "review": {"must_fix_initial": 0, "should_fix": 0, '
    '"fix_cycles_used": 0},\n'
    '  "health": {"lowest_agent_confidence": "HIGH", '
    '"any_incomplete_risk": false, '
    '"shortcuts": [], "recommendation": "EXIT_FOR_HUMAN_REVIEW", '
    '"downgrade_applied": false, "fix_loop_escalated": false},\n'
    '  "friction_highlights": [],\n'
    '  "blocker": {"stage": "stage1_plan", "reason": "plan_unreviewable", '
    '"details": "MUST_FIX persists after revision", '
    '"retry_eligible": false, "retry_delay_seconds": null},\n'
    '  "next_actions": []\n'
    "}\n"
    "AUTO_DEV_RESULT>>>"
)

# Mirrors _SENTINEL_251_BLOCKED_NO_RETRY's shape but at stage_reached=stage2_impl
# (IMPL), for use only against a task seeded at Stage.IMPL (#1019's stage-mismatch
# guard). _SENTINEL_251_BLOCKED_NO_RETRY itself stays at stage1_plan -- it is also
# used against a PLAN-stage task elsewhere and must not be repurposed in place.
_SENTINEL_918_IMPL_BLOCKED_NO_RETRY = (
    "<<<AUTO_DEV_RESULT\n"
    "{\n"
    '  "schema_version": 2,\n'
    '  "ticket_id": "137",\n'
    '  "status": "blocked",\n'
    '  "stage_reached": "stage2_impl",\n'
    '  "scope": {"tier": "small", "files": 0, "lines_estimate": 0, '
    '"lines_actual": 0, "forbidden_touched": false},\n'
    '  "plan_source": "linear_existing",\n'
    '  "branch": null,\n'
    '  "worktree_path": null,\n'
    '  "fork_point_sha": null,\n'
    '  "commits": [],\n'
    '  "pr": null,\n'
    '  "review": {"must_fix_initial": 0, "should_fix": 0, '
    '"fix_cycles_used": 0},\n'
    '  "health": {"lowest_agent_confidence": "HIGH", '
    '"any_incomplete_risk": false, '
    '"shortcuts": [], "recommendation": "EXIT_FOR_HUMAN_REVIEW", '
    '"downgrade_applied": false, "fix_loop_escalated": false},\n'
    '  "friction_highlights": [],\n'
    '  "blocker": {"stage": "stage2_impl", "reason": "plan_unreviewable", '
    '"details": "MUST_FIX persists after revision", '
    '"retry_eligible": false, "retry_delay_seconds": null},\n'
    '  "next_actions": []\n'
    "}\n"
    "AUTO_DEV_RESULT>>>"
)

# mirrors _premises_pending_payload in test_auto_dev_result.py at schema_version=2
_SENTINEL_316_PREMISES_PENDING_V2 = (
    "<<<AUTO_DEV_RESULT\n"
    "{\n"
    '  "schema_version": 2,\n'
    '  "ticket_id": "137",\n'
    '  "status": "premises_pending_verification",\n'
    '  "stage_reached": "stage1_plan",\n'
    '  "scope": {"tier": "small", "files": 2, "lines_estimate": 40, '
    '"lines_actual": null, "forbidden_touched": false},\n'
    '  "plan_source": "linear_existing",\n'
    '  "branch": null,\n'
    '  "worktree_path": null,\n'
    '  "fork_point_sha": null,\n'
    '  "commits": [],\n'
    '  "pr": null,\n'
    '  "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},\n'
    '  "health": {"lowest_agent_confidence": "HIGH", "any_incomplete_risk": false, '
    '"shortcuts": [], "recommendation": "PROCEED", "downgrade_applied": false, '
    '"fix_loop_escalated": false},\n'
    '  "friction_highlights": [],\n'
    '  "blocker": null,\n'
    '  "premises": [{"claim": "PR #198 codified a deliberate decision"}],\n'
    '  "ambiguities": [],\n'
    '  "next_actions": ["user_verify_premises"]\n'
    "}\n"
    "AUTO_DEV_RESULT>>>"
)

# mirrors _ambiguities_pending_payload in test_auto_dev_result.py at schema_version=2
_SENTINEL_316_AMBIGUITIES_PENDING_V2 = (
    "<<<AUTO_DEV_RESULT\n"
    "{\n"
    '  "schema_version": 2,\n'
    '  "ticket_id": "137",\n'
    '  "status": "ambiguities_pending_resolution",\n'
    '  "stage_reached": "stage1_plan",\n'
    '  "scope": {"tier": "small", "files": 2, "lines_estimate": 40, '
    '"lines_actual": null, "forbidden_touched": false},\n'
    '  "plan_source": "linear_existing",\n'
    '  "branch": null,\n'
    '  "worktree_path": null,\n'
    '  "fork_point_sha": null,\n'
    '  "commits": [],\n'
    '  "pr": null,\n'
    '  "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},\n'
    '  "health": {"lowest_agent_confidence": "HIGH", "any_incomplete_risk": false, '
    '"shortcuts": [], "recommendation": "PROCEED", "downgrade_applied": false, '
    '"fix_loop_escalated": false},\n'
    '  "friction_highlights": [],\n'
    '  "blocker": null,\n'
    '  "ambiguities": [{"question": "Should we retry on timeout?"}],\n'
    '  "premises": [],\n'
    '  "next_actions": ["user_resolve_ambiguities"]\n'
    "}\n"
    "AUTO_DEV_RESULT>>>"
)

# Sentinel for GitHub issue #263 regression tests.
# schema_version=99 is not in SUPPORTED_SCHEMA_VERSIONS, so parse_stdout
# returns BlockedResult(reason=BLOCKER_REASON_SCHEMA_VERSION_UNSUPPORTED).
_SENTINEL_263_SCHEMA_VERSION_UNSUPPORTED = (
    "<<<AUTO_DEV_RESULT\n"
    '{"schema_version": 99, "status": "shipped"}\n'
    "AUTO_DEV_RESULT>>>"
)

# Sentinel fixtures for GitHub issue #918 late-rescue tests. ticket_id "137"
# matches TestSignalStop.SEED_TICKET_ID; stage_complete is a PR-less
# intermediate success that advances the staged pipeline.
_SENTINEL_918_STAGE_COMPLETE = (
    "<<<AUTO_DEV_RESULT\n"
    "{\n"
    '  "schema_version": 4,\n'
    '  "ticket_id": "137",\n'
    '  "status": "stage_complete",\n'
    '  "stage_reached": "stage2_impl",\n'
    '  "scope": {"tier": "small", "files": 3, "lines_estimate": 60, '
    '"lines_actual": 55, "forbidden_touched": false},\n'
    '  "plan_source": "github_issue_existing",\n'
    '  "branch": "dev/137",\n'
    '  "worktree_path": null,\n'
    '  "fork_point_sha": "abc918",\n'
    '  "commits": ["sha918"],\n'
    '  "pr": null,\n'
    '  "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},\n'
    '  "health": {"lowest_agent_confidence": "HIGH", "any_incomplete_risk": false, '
    '"shortcuts": [], "recommendation": "PROCEED", "downgrade_applied": false, '
    '"fix_loop_escalated": false},\n'
    '  "friction_highlights": [],\n'
    '  "blocker": null,\n'
    '  "next_actions": []\n'
    "}\n"
    "AUTO_DEV_RESULT>>>"
)

# Malformed sentinel: status='proceed' is not a valid Status, so parse_stdout
# yields BlockedResult(status_unknown) — carries no success signal.
_SENTINEL_918_MALFORMED = (
    "<<<AUTO_DEV_RESULT\n"
    '{"schema_version": 4, "ticket_id": "137", "status": "proceed"}\n'
    "AUTO_DEV_RESULT>>>"
)

# GitHub #1149: a LATER-stage sentinel -- stage_reached=stage4b_pr_create
# (FINALIZE) against an IMPL-stage task row -- a legitimate self-escalation
# the row hasn't caught up to. Mirrors test_dispatch.py's
# test_later_stage_walks_forward_one_rung_at_a_time fixture shape.
_SENTINEL_1149_LATER_STAGE_BLOCKED = (
    "<<<AUTO_DEV_RESULT\n"
    "{\n"
    '  "schema_version": 4,\n'
    '  "ticket_id": "137",\n'
    '  "status": "blocked",\n'
    '  "stage_reached": "stage4b_pr_create",\n'
    '  "scope": {"tier": "small", "files": 3, "lines_estimate": 60, '
    '"lines_actual": 55, "forbidden_touched": false},\n'
    '  "plan_source": "github_issue_existing",\n'
    '  "branch": "dev/137",\n'
    '  "worktree_path": null,\n'
    '  "fork_point_sha": "abc1149",\n'
    '  "commits": ["sha1149"],\n'
    '  "pr": null,\n'
    '  "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},\n'
    '  "health": {"lowest_agent_confidence": "HIGH", "any_incomplete_risk": false, '
    '"shortcuts": [], "recommendation": "PROCEED", "downgrade_applied": false, '
    '"fix_loop_escalated": false},\n'
    '  "friction_highlights": [],\n'
    '  "blocker": {"stage": "stage4b_pr_create", "reason": "merge_gate_failed", '
    '"retry_eligible": false, "details": "self-escalated", "next_actions": []},\n'
    '  "next_actions": []\n'
    "}\n"
    "AUTO_DEV_RESULT>>>"
)


class TestSentinelFrameAfter:
    """Direct tests for _sentinel_frame_after, the false-park guard (#2135).

    Negative evidence only. It answers "could a sentinel frame have landed
    after the worker stamped its marker?", and a True answer only ever
    SUPPRESSES a park. Everything it cannot rule out -- an unorderable record
    timestamp, an unreadable file, an undecodable line -- therefore counts as
    True. Only a clean read that finds no frame may permit a park.
    """

    PIVOT = datetime(2026, 1, 1, 0, 3, tzinfo=UTC)
    BEFORE = "2026-01-01T00:02:00+00:00"
    AFTER = "2026-01-01T00:04:00+00:00"

    @staticmethod
    def _write(tmp_path: Path, records: list[dict[str, object]]) -> Path:
        transcript = tmp_path / "t.jsonl"
        transcript.write_text(
            "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8"
        )
        return transcript

    @pytest.mark.parametrize(
        ("case", "text"),
        [
            pytest.param("open", _OPEN_SENTINEL, id="open-marker-only"),
            pytest.param("close", _CLOSE_SENTINEL, id="close-marker-only"),
            pytest.param(
                "complete",
                f"{_OPEN_SENTINEL}\n{{}}\n{_CLOSE_SENTINEL}",
                id="complete-frame",
            ),
        ],
    )
    def test_any_frame_marker_after_the_pivot_is_true(
        self, tmp_path: Path, case: str, text: str
    ) -> None:
        transcript = self._write(tmp_path, [_ul_record(text, self.AFTER)])

        assert _sentinel_frame_after(transcript, self.PIVOT) is True

    def test_a_frame_before_the_pivot_is_false(self, tmp_path: Path) -> None:
        transcript = self._write(tmp_path, [_ul_record(_OPEN_SENTINEL, self.BEFORE)])

        assert _sentinel_frame_after(transcript, self.PIVOT) is False

    def test_a_frame_exactly_at_the_pivot_is_true(self, tmp_path: Path) -> None:
        """``>=``: equality counts as after, the conservative direction."""
        transcript = self._write(
            tmp_path, [_ul_record(_OPEN_SENTINEL, "2026-01-01T00:03:00+00:00")]
        )

        assert _sentinel_frame_after(transcript, self.PIVOT) is True

    @pytest.mark.parametrize(
        ("case", "timestamp"),
        [
            pytest.param("absent", None, id="no-timestamp"),
            pytest.param("unparseable", "not-a-timestamp", id="unparseable"),
            pytest.param("naive", "2026-01-01T00:02:00", id="naive"),
        ],
    )
    def test_an_unorderable_timestamp_counts_as_after(
        self, tmp_path: Path, case: str, timestamp: str | None
    ) -> None:
        transcript = self._write(tmp_path, [_ul_record(_OPEN_SENTINEL, timestamp)])

        assert _sentinel_frame_after(transcript, self.PIVOT) is True

    def test_no_frame_text_is_false(self, tmp_path: Path) -> None:
        transcript = self._write(tmp_path, [_ul_record("just narration", self.AFTER)])

        assert _sentinel_frame_after(transcript, self.PIVOT) is False

    def test_a_missing_file_is_false(self, tmp_path: Path) -> None:
        """Absence is the caller's decision, not this helper's."""
        assert _sentinel_frame_after(tmp_path / "nope.jsonl", self.PIVOT) is False

    def test_an_unreadable_file_is_true(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        transcript = self._write(tmp_path, [_ul_record("narration", self.AFTER)])

        def _boom(*_a: object, **_kw: object) -> None:
            msg = "permission denied"
            raise PermissionError(msg)

        monkeypatch.setattr("pathlib.Path.open", _boom)

        assert _sentinel_frame_after(transcript, self.PIVOT) is True

    def test_a_torn_final_line_is_true(self, tmp_path: Path) -> None:
        """A half-written final record at Stop time is exactly the A5 hazard."""
        transcript = self._write(tmp_path, [_ul_record("narration", self.BEFORE)])
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(f'{_OPEN_SENTINEL} {{"status": "blo')

        assert _sentinel_frame_after(transcript, self.PIVOT) is True

    def test_a_non_json_line_mid_file_is_true(self, tmp_path: Path) -> None:
        """``errors="replace"`` means invalid bytes inside otherwise-valid JSON
        never raise; an unparseable LINE is the actual trigger."""
        transcript = self._write(tmp_path, [_ul_record("narration", self.BEFORE)])
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write("not json\n")

        assert _sentinel_frame_after(transcript, self.PIVOT) is True


class TestParseSentinelFromTranscript:
    """Tests for _parse_sentinel_from_transcript (GitHub issue #225).

    Headless DAEMON sessions complete via signal_stop and assign
    session.last_result, so their sentinels are captured before the
    orchestrator sees the SESSION_COMPLETED event. This helper walks
    the same Claude transcript JSONL the bool checker uses, but on a
    sentinel hit it returns the parsed AutoDevResult (or BlockedResult
    for malformed blocks) instead of throwing the parse away.
    """

    def _write_transcript(
        self,
        worktree: Path,
        claude_session_id: str,
        assistant_text: str,
        home: Path,
        extra_records: list[dict[str, object]] | None = None,
    ) -> None:
        # Not the shared _write_stop_hook_transcript: this one can prefix the
        # final assistant record with arbitrary extra JSONL records (see the
        # extra_records=[example_record] call below), a genuinely different
        # shape than that helper's single-record write.
        encoded = str(worktree).replace("/", "-").replace(".", "-")
        project_dir = home / ".claude" / "projects" / encoded
        project_dir.mkdir(parents=True, exist_ok=True)
        record = {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": assistant_text}],
            },
        }
        prefix = ""
        if extra_records:
            prefix = "\n".join(json.dumps(r) for r in extra_records) + "\n"
        (project_dir / f"{claude_session_id}.jsonl").write_text(
            prefix + json.dumps(record) + "\n"
        )

    def test_returns_auto_dev_result_on_clean_sentinel(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Clean sentinel block → AutoDevResult instance, not bool or BlockedResult."""
        from cw.auto_dev_result import AutoDevResult
        from cw.cli._sentinels import _parse_sentinel_from_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-215"
        worktree.mkdir(parents=True)
        self._write_transcript(
            worktree, "uuid-215", _SENTINEL_215_PLAN_PENDING, fake_home
        )

        parsed = _parse_sentinel_from_transcript(
            str(worktree), "uuid-215", ticket_id="215"
        )
        assert isinstance(parsed, AutoDevResult)
        assert parsed.status == "plan_pending_approval"
        assert parsed.ticket_id == "215"

    def test_returns_auto_dev_result_for_blocked_sentinel(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Regression fixture: real #214 transcript shape parses cleanly."""
        from cw.auto_dev_result import AutoDevResult
        from cw.cli._sentinels import _parse_sentinel_from_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-214"
        worktree.mkdir(parents=True)
        self._write_transcript(worktree, "uuid-214", _SENTINEL_214_BLOCKED, fake_home)

        parsed = _parse_sentinel_from_transcript(
            str(worktree), "uuid-214", ticket_id="214"
        )
        assert isinstance(parsed, AutoDevResult)
        assert parsed.status == "blocked"
        assert parsed.ticket_id == "214"
        assert parsed.blocker is not None
        assert parsed.blocker.reason == "agent_block"

    def test_returns_blocked_result_when_sentinel_json_invalid(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Sentinel framing present but inner JSON malformed → BlockedResult.

        Mirrors parse_stdout's §6 (3) handling: the parser does not raise.
        """
        from cw.auto_dev_result import BlockedResult
        from cw.cli._sentinels import _parse_sentinel_from_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-bad"
        worktree.mkdir(parents=True)
        bad_sentinel = "<<<AUTO_DEV_RESULT\n{this is not valid JSON\nAUTO_DEV_RESULT>>>"
        self._write_transcript(worktree, "uuid-bad", bad_sentinel, fake_home)

        parsed = _parse_sentinel_from_transcript(
            str(worktree), "uuid-bad", ticket_id="bad"
        )
        assert isinstance(parsed, BlockedResult)
        assert parsed.status == "blocked"

    def test_warned_blocks_dedups_repeated_malformed_block_across_calls(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A shared ``warned_blocks`` set dedups the same malformed block's
        WARNING across repeated ``_parse_sentinel_from_transcript`` calls
        against an unchanged transcript (issue #1247).
        """
        import logging

        from cw.auto_dev_result import BlockedResult
        from cw.cli._sentinels import _parse_sentinel_from_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-warn-dedup"
        worktree.mkdir(parents=True)
        bad_sentinel = "<<<AUTO_DEV_RESULT\n{this is not valid JSON\nAUTO_DEV_RESULT>>>"
        self._write_transcript(worktree, "uuid-warn-dedup", bad_sentinel, fake_home)

        warned_blocks: set[str] = set()
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            parsed1 = _parse_sentinel_from_transcript(
                str(worktree),
                "uuid-warn-dedup",
                ticket_id="bad",
                warned_blocks=warned_blocks,
            )
            parsed2 = _parse_sentinel_from_transcript(
                str(worktree),
                "uuid-warn-dedup",
                ticket_id="bad",
                warned_blocks=warned_blocks,
            )
        assert isinstance(parsed1, BlockedResult)
        assert isinstance(parsed2, BlockedResult)
        matching = [
            rec for rec in caplog.records if "did not parse as JSON" in rec.message
        ]
        assert len(matching) == 1

    def test_warned_blocks_dedups_malformed_last_block_after_an_earlier_valid_one(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Two blocks in ONE text: the malformed last block decides, and the
        shared ``warned_blocks`` set dedups its WARNING across repeated scans
        (issues #1247, #2515).
        """
        import logging

        from cw.auto_dev_result import BlockedResult
        from cw.cli._sentinels import _parse_sentinel_from_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-warn-dedup-multi"
        worktree.mkdir(parents=True)
        good_sentinel = (
            "<<<AUTO_DEV_RESULT\n"
            + json.dumps(_stage_complete_payload())
            + "\nAUTO_DEV_RESULT>>>"
        )
        bad_sentinel = "<<<AUTO_DEV_RESULT\n{this is not valid JSON\nAUTO_DEV_RESULT>>>"
        self._write_transcript(
            worktree,
            "uuid-warn-dedup-multi",
            good_sentinel + "\n" + bad_sentinel,
            fake_home,
        )

        warned_blocks: set[str] = set()
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            parsed1 = _parse_sentinel_from_transcript(
                str(worktree),
                "uuid-warn-dedup-multi",
                ticket_id="GEN-stage-complete",
                warned_blocks=warned_blocks,
            )
            parsed2 = _parse_sentinel_from_transcript(
                str(worktree),
                "uuid-warn-dedup-multi",
                ticket_id="GEN-stage-complete",
                warned_blocks=warned_blocks,
            )
        assert isinstance(parsed1, BlockedResult)
        assert isinstance(parsed2, BlockedResult)
        matching = [
            rec for rec in caplog.records if "did not parse as JSON" in rec.message
        ]
        assert len(matching) == 1

    def test_returns_none_when_no_sentinel(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No sentinel in transcript → None (distinct from BlockedResult).

        Callers (signal_stop) use None to mean "no result yet, defer or
        time out per budget"; a non-None return means the agent emitted
        something — even an invalid block — and we should capture it.
        """
        from cw.cli._sentinels import _parse_sentinel_from_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-empty"
        worktree.mkdir(parents=True)
        self._write_transcript(
            worktree, "uuid-empty", "Status update with no sentinel.", fake_home
        )

        assert _parse_sentinel_from_transcript(str(worktree), "uuid-empty") is None

    def test_returns_none_when_transcript_missing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Missing transcript file → None (fail-open like the bool helper)."""
        from cw.cli._sentinels import _parse_sentinel_from_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        worktree = tmp_path / "wt" / "auto-dev-missing"
        worktree.mkdir(parents=True)

        assert _parse_sentinel_from_transcript(str(worktree), "uuid-missing") is None

    def test_returns_none_when_session_id_is_none(
        self,
        tmp_path: Path,
    ) -> None:
        """No claude_session_id → None without touching the filesystem."""
        from cw.cli._sentinels import _parse_sentinel_from_transcript

        assert _parse_sentinel_from_transcript(str(tmp_path), None) is None

    def test_skips_non_assistant_records(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Sentinel inside a user message must not be captured.

        Mirrors the bool helper's same-block scoping — only assistant text
        emissions count as a real sentinel.
        """
        from cw.cli._sentinels import _parse_sentinel_from_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        worktree = tmp_path / "wt" / "auto-dev-userblock"
        worktree.mkdir(parents=True)
        encoded = str(worktree).replace("/", "-").replace(".", "-")
        project_dir = fake_home / ".claude" / "projects" / encoded
        project_dir.mkdir(parents=True)
        user_record = {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {"type": "text", "text": _SENTINEL_215_PLAN_PENDING},
                ],
            },
        }
        (project_dir / "uuid-userblock.jsonl").write_text(
            json.dumps(user_record) + "\n"
        )

        assert _parse_sentinel_from_transcript(str(worktree), "uuid-userblock") is None

    def test_last_match_skips_documented_example(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Documented example first, real sentinel last → real result returned.

        Regression for GitHub #591: the live-guard monitor latched onto the
        illustrative pr=42/PROJ-1234 block instead of the real result.
        """
        from cw.auto_dev_result import AutoDevResult
        from cw.cli._sentinels import _parse_sentinel_from_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        worktree = tmp_path / "wt" / "auto-dev-591a"
        worktree.mkdir(parents=True)

        example_payload = {
            "schema_version": 4,
            "ticket_id": "PROJ-1234",
            "status": "shipped",
            "stage_reached": "stage5_post_create",
            "scope": {
                "tier": "small",
                "files": 3,
                "lines_estimate": 42,
                "lines_actual": 47,
                "forbidden_touched": False,
            },
            "plan_source": "linear_existing",
            "branch": "dev/proj-1234-fix-login",
            "worktree_path": "~/.cw/wt/abc/auto-dev-proj-1234",
            "fork_point_sha": "abc1234",
            "commits": ["sha1", "sha2"],
            "pr": {
                "number": 42,
                "url": "https://github.com/.../pull/42",
                "auto_merge": True,
                "base": "main",
            },
            "review": {"must_fix_initial": 0, "should_fix": 1, "fix_cycles_used": 0},
            "health": {
                "lowest_agent_confidence": "MEDIUM",
                "any_incomplete_risk": False,
                "shortcuts": [],
                "recommendation": "PROCEED",
                "downgrade_applied": False,
                "fix_loop_escalated": False,
            },
            "friction_highlights": [],
            "blocker": None,
            "next_actions": ["wait_for_ci"],
        }
        example_frame = (
            f"<<<AUTO_DEV_RESULT\n{json.dumps(example_payload)}\nAUTO_DEV_RESULT>>>"
        )
        example_record: dict[str, object] = {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": example_frame}],
            },
        }
        self._write_transcript(
            worktree,
            "uuid-591a",
            _SENTINEL_215_PLAN_PENDING,
            fake_home,
            extra_records=[example_record],
        )

        parsed = _parse_sentinel_from_transcript(
            str(worktree), "uuid-591a", ticket_id="215"
        )
        assert isinstance(parsed, AutoDevResult)
        assert parsed.ticket_id == "215"
        assert parsed.status == "plan_pending_approval"

    def test_example_only_returns_none(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Only the documented example block present → None (no real sentinel).

        Regression for GitHub #591: a freshly-spawned session that only has
        the prompt's illustrative block must not report as shipped.
        """
        from cw.cli._sentinels import _parse_sentinel_from_transcript

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        worktree = tmp_path / "wt" / "auto-dev-591b"
        worktree.mkdir(parents=True)

        example_payload = {
            "schema_version": 4,
            "ticket_id": "PROJ-1234",
            "status": "shipped",
            "stage_reached": "stage5_post_create",
            "scope": {
                "tier": "small",
                "files": 3,
                "lines_estimate": 42,
                "lines_actual": 47,
                "forbidden_touched": False,
            },
            "plan_source": "linear_existing",
            "branch": "dev/proj-1234-fix-login",
            "worktree_path": "~/.cw/wt/abc/auto-dev-proj-1234",
            "fork_point_sha": "abc1234",
            "commits": ["sha1", "sha2"],
            "pr": {
                "number": 42,
                "url": "https://github.com/.../pull/42",
                "auto_merge": True,
                "base": "main",
            },
            "review": {"must_fix_initial": 0, "should_fix": 1, "fix_cycles_used": 0},
            "health": {
                "lowest_agent_confidence": "MEDIUM",
                "any_incomplete_risk": False,
                "shortcuts": [],
                "recommendation": "PROCEED",
                "downgrade_applied": False,
                "fix_loop_escalated": False,
            },
            "friction_highlights": [],
            "blocker": None,
            "next_actions": ["wait_for_ci"],
        }
        example_sentinel = (
            f"<<<AUTO_DEV_RESULT\n{json.dumps(example_payload)}\nAUTO_DEV_RESULT>>>"
        )
        self._write_transcript(worktree, "uuid-591b", example_sentinel, fake_home)

        assert (
            _parse_sentinel_from_transcript(
                str(worktree), "uuid-591b", ticket_id="591b"
            )
            is None
        )


class TestCompletion:
    def test_completion_command_bash(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["completion", "bash"])
        assert "_CW_COMPLETE=bash_source" in result.output

    def test_completion_command_zsh(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["completion", "zsh"])
        assert "_CW_COMPLETE=zsh_source" in result.output

    def test_completion_command_fish(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["completion", "fish"])
        assert "_CW_COMPLETE=fish_source" in result.output

    def test_completion_command_invalid_shell(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["completion", "powershell"])
        assert result.exit_code != 0

    def test_completion_shows_in_help(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["completion", "--help"])
        assert result.exit_code == 0
        assert "shell completion" in result.output.lower()


class TestCompleteCallbacks:
    def test_complete_client_matches(
        self,
        tmp_config_dir: Path,
    ) -> None:
        write_clients_yaml(
            ClientSpec("alpha", "/tmp/a"),
            ClientSpec("beta", "/tmp/b"),
            ClientSpec("apricot", "/tmp/c"),
        )

        # None ctx/param are fine - callbacks don't use them
        items = _complete_client(
            cast("click.Context", None), cast("click.Parameter", None), "a"
        )
        names = [item.value for item in items]
        assert "alpha" in names
        assert "apricot" in names
        assert "beta" not in names

    def test_complete_client_empty_prefix(
        self,
        tmp_config_dir: Path,
    ) -> None:
        write_clients_yaml(ClientSpec("alpha", "/tmp/a"), ClientSpec("beta", "/tmp/b"))

        items = _complete_client(
            cast("click.Context", None), cast("click.Parameter", None), ""
        )
        names = [item.value for item in items]
        assert "alpha" in names
        assert "beta" in names

    def test_complete_session_filters_completed(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
    ) -> None:
        state = CwState(
            sessions=[
                Session(
                    id="comp0001",
                    name="test-client/impl",
                    client="test-client",
                    purpose=SessionPurpose.IMPL,
                    status=SessionStatus.BACKGROUNDED,
                    workspace_path=sample_client.workspace_path,
                ),
                Session(
                    id="comp0002",
                    name="test-client/impl-done",
                    client="test-client",
                    purpose=SessionPurpose.IMPL,
                    status=SessionStatus.COMPLETED,
                    workspace_path=sample_client.workspace_path,
                ),
            ]
        )
        save_state(state)

        items = _complete_session(
            cast("click.Context", None), cast("click.Parameter", None), ""
        )
        names = [item.value for item in items]
        assert "test-client/impl" in names
        assert "test-client/impl-done" not in names

    def test_complete_session_prefix_filter(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
    ) -> None:
        state = CwState(
            sessions=[
                Session(
                    id="pref0001",
                    name="alpha/impl",
                    client="alpha",
                    purpose=SessionPurpose.IMPL,
                    status=SessionStatus.ACTIVE,
                    workspace_path=sample_client.workspace_path,
                ),
                Session(
                    id="pref0002",
                    name="beta/impl",
                    client="beta",
                    purpose=SessionPurpose.IMPL,
                    status=SessionStatus.ACTIVE,
                    workspace_path=sample_client.workspace_path,
                ),
            ]
        )
        save_state(state)

        items = _complete_session(
            cast("click.Context", None), cast("click.Parameter", None), "alpha"
        )
        names = [item.value for item in items]
        assert "alpha/impl" in names
        assert "beta/impl" not in names


class TestListSessions:
    def test_empty_state(
        self,
        tmp_config_dir: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        save_state(CwState())

        _display_sessions()

        output = capsys.readouterr().out
        assert "No sessions tracked" in output

    def test_filters_completed(
        self,
        tmp_config_dir: Path,
        sample_state: CwState,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        save_state(sample_state)

        _display_sessions()

        output = capsys.readouterr().out
        # Active and backgrounded should appear, completed should not
        assert "sess0001" in output
        assert "sess0002" in output
        assert "sess0003" not in output

    @freeze_time("2025-01-15 12:00:00", tz_offset=0)
    def test_formats_table(
        self,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        state = CwState(
            sessions=[
                Session(
                    id="fmt00001",
                    name="test-client/impl",
                    client="test-client",
                    purpose=SessionPurpose.IMPL,
                    status=SessionStatus.ACTIVE,
                    workspace_path=sample_client.workspace_path,
                    started_at=datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC),
                )
            ]
        )
        save_state(state)

        _display_sessions()

        output = capsys.readouterr().out
        assert "CLIENT" in output
        assert "PURPOSE" in output
        assert "STATUS" in output
        assert "test-client" in output
        assert "2h ago" in output


class TestShowStatus:
    @freeze_time("2025-01-15 12:00:00", tz_offset=0)
    def test_counts_and_formatting(
        self,
        tmp_config_dir: Path,
        sample_state: CwState,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        write_clients_yaml(
            ClientSpec("test-client", "/tmp/ws"), ClientSpec("other-client", "/tmp/ws2")
        )

        save_state(sample_state)

        _display_status()

        output = capsys.readouterr().out
        assert "Clients configured: 2" in output
        assert "Active sessions:    1" in output
        assert "Backgrounded:       1" in output


class TestShowStatusFreshness:
    def test_status_shows_freshness_gate_for_gated_client(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """cw status surfaces freshness-gated client with operator hint."""
        from datetime import UTC, datetime

        from cw.dispatch import FRESHNESS_MAIN_DIVERGED
        from cw.models import DispatchSkipReason
        from cw.orchestrate import TickSummary

        tick = TickSummary(
            claimed=0,
            pending=3,
            running=0,
            cap=2,
            skip_reason=DispatchSkipReason.FRESHNESS_GATE,
            tick_at=datetime.now(UTC),
            freshness_detail=FRESHNESS_MAIN_DIVERGED,
            blocked_branch=None,
        )
        monkeypatch.setattr(
            "cw.cli.sessions.latest_tick_summary_by_client",
            lambda: {"my-client": tick},
        )

        _display_status()

        output = capsys.readouterr().out
        assert "Freshness gates (action required):" in output
        assert "my-client" in output
        assert "pull --rebase" in output

    def test_status_omits_freshness_section_when_no_gated_clients(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """No freshness section when skip_reason is not freshness_gate."""
        from datetime import UTC, datetime

        from cw.models import DispatchSkipReason
        from cw.orchestrate import TickSummary

        tick = TickSummary(
            claimed=1,
            pending=0,
            running=1,
            cap=2,
            skip_reason=DispatchSkipReason.NO_PENDING,
            tick_at=datetime.now(UTC),
        )
        monkeypatch.setattr(
            "cw.cli.sessions.latest_tick_summary_by_client",
            lambda: {"my-client": tick},
        )

        _display_status()

        output = capsys.readouterr().out
        assert "Freshness gates (action required):" not in output
        assert "freshness_gate" not in output

    def test_status_shows_fail_open_freshness_warning(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """cw status reports fetch failure while making clear dispatch proceeded."""
        from datetime import UTC, datetime

        from cw.models import DispatchSkipReason
        from cw.orchestrate import TickSummary

        tick = TickSummary(
            claimed=1,
            pending=0,
            running=1,
            cap=2,
            skip_reason=DispatchSkipReason.NONE,
            tick_at=datetime.now(UTC),
            freshness_detail="fetch_failed: fatal: Could not resolve host",
        )
        monkeypatch.setattr(
            "cw.cli.sessions.latest_tick_summary_by_client",
            lambda: {"my-client": tick},
        )

        _display_status()

        output = capsys.readouterr().out
        assert "Freshness warnings (dispatch proceeded):" in output
        assert "freshness check failed (fetch_failed)" in output
        assert "dispatch proceeded" in output
        assert "fatal: Could not resolve host" in output


class TestInitCli:
    def test_init_with_args(
        self,
        tmp_config_dir: Path,
        make_git_repo: Callable[[str], Path],
    ) -> None:
        repo = make_git_repo("my-repo")

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["init", "my-repo", "--path", str(repo), "--no-onboarding"],
        )
        assert result.exit_code == 0, result.output
        assert "Added client 'my-repo'" in result.output
        assert "cw init my-repo --onboard-only" in result.output
        assert "Onboarding skipped (optional)" in result.output

    def test_init_no_onboarding_warns(
        self,
        tmp_config_dir: Path,
        make_git_repo: Callable[[str], Path],
    ) -> None:
        """--no-onboarding names what was left out and that it is optional."""
        repo = make_git_repo("my-repo")

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["init", "my-repo", "--path", str(repo), "--no-onboarding"],
        )
        assert result.exit_code == 0, result.output
        assert "Onboarding skipped (optional)" in result.output
        assert "cw init my-repo --onboard-only" in result.output
        for added in (".mcp.json", "Bash(cw:*)", "SessionStart hook", "CLAUDE.md"):
            assert added in result.output
        assert "cw skills install" in result.output
        assert "cw start" not in result.output

    def test_init_with_branch(
        self,
        tmp_config_dir: Path,
        make_git_repo: Callable[[str], Path],
    ) -> None:
        repo = make_git_repo("my-repo")

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "init",
                "my-repo",
                "--path",
                str(repo),
                "--branch",
                "develop",
                "--no-onboarding",
            ],
        )
        assert result.exit_code == 0, result.output

        clients = load_clients()
        assert "my-repo" in clients
        assert clients["my-repo"].default_branch == "develop"

    def test_init_rejects_purposes_option(
        self,
        tmp_config_dir: Path,
        make_git_repo: Callable[[str], Path],
    ) -> None:
        repo = make_git_repo("my-repo")

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "init",
                "my-repo",
                "--path",
                str(repo),
                "--purposes",
                "impl",
                "--no-onboarding",
            ],
        )
        assert result.exit_code == 2, result.output
        assert "No such option" in result.output
        assert "purposes" not in {p.name for p in main.commands["init"].params}

    def test_init_interactive(
        self,
        tmp_config_dir: Path,
        make_git_repo: Callable[[str], Path],
    ) -> None:
        repo = make_git_repo("my-repo")

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["init", "--no-onboarding"],
            input=f"my-repo\n{repo}\nmain\n\n",
        )
        assert result.exit_code == 0, result.output
        assert "Added client 'my-repo'" in result.output

        clients = load_clients()
        assert "my-repo" in clients
        assert clients["my-repo"].workspace_path == repo
        assert clients["my-repo"].default_branch == "main"

    def test_init_missing_path_errors(
        self,
        tmp_config_dir: Path,
    ) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["init", "my-repo"])
        assert result.exit_code != 0
        assert "Path is required" in result.output

    def test_init_duplicate_errors(
        self,
        tmp_config_dir: Path,
        make_git_repo: Callable[[str], Path],
    ) -> None:
        repo = make_git_repo("my-repo")

        # Add once
        runner = CliRunner()
        result = runner.invoke(
            main,
            ["init", "my-repo", "--path", str(repo)],
        )
        assert result.exit_code == 0

        # Try again — should fail
        result = runner.invoke(
            main,
            ["init", "my-repo", "--path", str(repo)],
        )
        assert result.exit_code != 0
        assert "already exists" in result.output

    def test_init_no_onboarding(
        self,
        tmp_config_dir: Path,
        make_git_repo: Callable[[str], Path],
    ) -> None:
        """--no-onboarding skips all four onboarding functions."""
        repo = make_git_repo("my-repo")

        with (
            patch("cw.cli.maintenance._client_setup.register_mcp_servers") as mock_mcp,
            patch(
                "cw.cli.maintenance._client_setup.install_cw_allowlist"
            ) as mock_allow,
            patch(
                "cw.cli.maintenance._client_setup.install_sessionstart_hook"
            ) as mock_hook,
            patch(
                "cw.cli.maintenance._client_setup.install_claude_md_snippet"
            ) as mock_md,
        ):
            runner = CliRunner()
            result = runner.invoke(
                main,
                ["init", "my-repo", "--path", str(repo), "--no-onboarding"],
            )

        assert result.exit_code == 0, result.output
        assert "Added client 'my-repo'" in result.output
        mock_mcp.assert_not_called()
        mock_allow.assert_not_called()
        mock_hook.assert_not_called()
        mock_md.assert_not_called()

    def test_init_onboard_only(
        self,
        tmp_config_dir: Path,
        make_git_repo: Callable[[str], Path],
    ) -> None:
        """--onboard-only calls onboarding functions and skips init_client."""
        repo = make_git_repo("my-repo")

        # Pre-register the client so --onboard-only can find it.
        runner = CliRunner()
        result = runner.invoke(
            main,
            ["init", "my-repo", "--path", str(repo), "--no-onboarding"],
        )
        assert result.exit_code == 0, f"Setup failed: {result.output}"

        with (
            patch("cw.cli.maintenance._client_setup.register_mcp_servers") as mock_mcp,
            patch(
                "cw.cli.maintenance._client_setup.install_cw_allowlist"
            ) as mock_allow,
            patch(
                "cw.cli.maintenance._client_setup.install_sessionstart_hook"
            ) as mock_hook,
            patch(
                "cw.cli.maintenance._client_setup.install_claude_md_snippet"
            ) as mock_md,
            patch("cw.cli.maintenance._client_setup.init_client") as mock_init,
        ):
            result = runner.invoke(
                main,
                ["init", "my-repo", "--onboard-only"],
            )

        assert result.exit_code == 0, result.output
        assert "Onboarding complete" in result.output
        mock_init.assert_not_called()
        mock_mcp.assert_called_once()
        mock_allow.assert_called_once()
        mock_hook.assert_called_once()
        mock_md.assert_called_once()

    def test_init_onboard_only_missing_client(
        self,
        tmp_config_dir: Path,
    ) -> None:
        """--onboard-only with nonexistent client name exits nonzero with error."""
        runner = CliRunner()
        result = runner.invoke(
            main,
            ["init", "no-such-client", "--onboard-only"],
        )

        assert result.exit_code != 0
        assert "no-such-client" in result.output

    def test_init_onboard_only_missing_name(
        self,
        tmp_config_dir: Path,
    ) -> None:
        """--onboard-only without a name exits nonzero with error."""
        runner = CliRunner()
        result = runner.invoke(
            main,
            ["init", "--onboard-only"],
        )

        assert result.exit_code != 0
        assert "Name is required" in result.output

    def test_init_no_onboarding_and_onboard_only_conflict(
        self,
        tmp_config_dir: Path,
        make_git_repo: Callable[[str], Path],
    ) -> None:
        """--no-onboarding and --onboard-only together exit nonzero with error."""
        repo = make_git_repo("my-repo")

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "init",
                "my-repo",
                "--path",
                str(repo),
                "--no-onboarding",
                "--onboard-only",
            ],
        )

        assert result.exit_code != 0
        assert "mutually exclusive" in result.output

    def test_init_calls_onboarding_with_correct_workspace(
        self,
        tmp_config_dir: Path,
        make_git_repo: Callable[[str], Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Default cw init calls all four onboarding functions with correct args."""
        from unittest.mock import MagicMock

        repo = make_git_repo("my-repo")

        mock_mcp = MagicMock()
        mock_allow = MagicMock()
        mock_hook = MagicMock()
        mock_md = MagicMock()

        monkeypatch.setattr(
            "cw.cli.maintenance._client_setup.register_mcp_servers", mock_mcp
        )
        monkeypatch.setattr(
            "cw.cli.maintenance._client_setup.install_cw_allowlist", mock_allow
        )
        monkeypatch.setattr(
            "cw.cli.maintenance._client_setup.install_sessionstart_hook", mock_hook
        )
        monkeypatch.setattr(
            "cw.cli.maintenance._client_setup.install_claude_md_snippet", mock_md
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["init", "my-repo", "--path", str(repo)],
        )

        assert result.exit_code == 0, result.output
        mock_mcp.assert_called_once_with(repo, "my-repo", on_write=ANY)
        mock_allow.assert_called_once()
        mock_hook.assert_called_once_with(repo, on_write=ANY)
        mock_md.assert_called_once_with(repo, on_write=ANY)
        assert "cw skills install" in result.output
        assert "cw start" not in result.output
        assert "Onboarding skipped" not in result.output


MERGE_CONFIG = ".claude/project-config.yaml"
MERGE_FALSE = "pr:\n  auto_merge: false\n"
MERGE_TRUE = "pr:\n  auto_merge: true\n"
_REPO_VIEW = ("repo", "view")
_COLLABORATORS = ("api", "--paginate")
_PR_LIST = ("pr", "list")


def _init(*args: object, answers: str | None = None) -> Result:
    return CliRunner().invoke(main, ["init", *map(str, args)], input=answers)


def _script_handoff(gh: FakeGhCli) -> None:
    """The three handoff reads, in the shapes the real gh printed (2026-12-22)."""
    gh.reply(
        *_REPO_VIEW,
        stdout='{"nameWithOwner":"acme/widgets","viewerPermission":"ADMIN"}\n',
    )
    gh.reply(*_COLLABORATORS, stdout="alice\nbob\n")
    gh.reply(*_PR_LIST, stdout='[{"autoMergeRequest":null,"number":7}]\n')


@pytest.mark.usefixtures("tmp_config_dir")
class TestInitSetup:
    """``cw init``'s merge default, setup record and ``--remove`` (#4419)."""

    @pytest.fixture(autouse=True)
    def user_settings(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        path = tmp_path / "user" / "settings.json"
        path.parent.mkdir()
        monkeypatch.setattr("cw.onboarding._CLAUDE_SETTINGS_PATH", path)
        return path

    @pytest.fixture
    def repo(self, make_git_repo: Callable[[str], Path]) -> Path:
        return make_git_repo("proj")

    @staticmethod
    def _registry() -> bytes | None:
        path = clients_file()
        return path.read_bytes() if path.exists() else None

    # --- the merge default -------------------------------------------------

    def test_init_no_onboarding_writes_default_and_no_global_grant(
        self, repo: Path, user_settings: Path
    ) -> None:
        result = _init("proj", "--path", repo, "--no-onboarding")
        assert result.exit_code == 0, result.output
        assert (repo / MERGE_CONFIG).read_text() == MERGE_FALSE
        assert f"wrote {repo.resolve() / MERGE_CONFIG}: pr.auto_merge: false" in (
            result.output
        )
        assert "a human merges" in result.output
        assert not user_settings.exists()
        assert not (repo / ".mcp.json").exists()
        assert not (repo / ".claude" / "settings.json").exists()

    @pytest.mark.parametrize("cause", ["dangling-symlink", "oserror"])
    def test_init_merge_default_write_failure_refuses_registration(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, cause: str
    ) -> None:
        before = self._registry()
        if cause == "dangling-symlink":
            (repo / ".claude").mkdir()
            (repo / MERGE_CONFIG).symlink_to("nowhere")
            expected = ("dangling symlink", "Repair or remove it")
        else:

            def _full(*_args: object, **_kwargs: object) -> None:
                raise OSError(28, "No space left on device")

            monkeypatch.setattr("cw.onboarding.atomic_write_bytes", _full)
            expected = ("No space left on device", "writable, then run cw init again")
        result = _init("proj", "--path", repo, "--no-onboarding")
        assert result.exit_code == 1
        assert "client 'proj' was not registered" in result.output
        for text in expected:
            assert text in result.output
        assert self._registry() == before
        assert not record_path("proj").exists()
        if cause == "oserror":
            assert not (repo / ".claude").exists()

    @pytest.mark.parametrize("want_true", [False, True])
    def test_init_registration_failure_rolls_back_merge_default(
        self,
        repo: Path,
        gh: FakeGhCli,
        monkeypatch: pytest.MonkeyPatch,
        want_true: bool,
    ) -> None:
        _script_handoff(gh)
        before = self._registry()
        seen: list[str] = []

        def _full(*_args: object) -> None:
            seen.append((repo / MERGE_CONFIG).read_text())
            raise OSError(28, "No space left on device")

        monkeypatch.setattr("cw.config.atomic_write_text", _full)
        flags = ["--auto-merge"] if want_true else []
        result = _init("proj", "--path", repo, "--no-onboarding", *flags)
        assert result.exit_code != 0
        assert seen == [MERGE_FALSE]
        assert not (repo / ".claude").exists()
        assert not record_path("proj").exists()
        assert self._registry() == before

    def test_init_non_git_path_still_refused(self, tmp_path: Path) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        before = self._registry()
        result = _init("proj", "--path", plain)
        assert result.exit_code == 1
        assert "Path is not a git repository" in result.output
        assert self._registry() == before
        assert list(plain.iterdir()) == []

    @pytest.mark.parametrize(
        ("content", "report"),
        [
            ("pr:\n  tool: gh\n", "unset: current behavior allows arming"),
            (MERGE_TRUE, "unchanged: pr.auto_merge: true"),
            ("pr: [x\n", "unreadable: cw refuses to arm auto-merge until it is fixed"),
        ],
    )
    def test_init_existing_config_is_reported_and_kept(
        self, repo: Path, content: str, report: str
    ) -> None:
        _write_project_config_yaml(repo, content)
        result = _init("proj", "--path", repo, "--no-onboarding", "--no-auto-merge")
        assert result.exit_code == 0, result.output
        assert report in result.output
        assert "was not applied" in result.output
        assert (repo / MERGE_CONFIG).read_text() == content

    @pytest.mark.parametrize("layout", NO_MAIN_CHECKOUT)
    @pytest.mark.parametrize("flags", [(), ("--no-onboarding",)])
    def test_init_commit_first_layouts_refuse_registration(
        self, repo: Path, tmp_path: Path, layout: str, flags: tuple[str, ...]
    ) -> None:
        path = build_layout(layout, repo, tmp_path)
        before = self._registry()
        result = _init("proj", "--path", path, *flags)
        assert result.exit_code == 1, result.output
        assert "was not registered" in result.output
        assert "Commit .claude/project-config.yaml" in result.output
        assert self._registry() == before
        assert not list(tmp_path.rglob("project-config.yaml"))

    def test_init_refusal_names_an_uncommitted_file_the_gate_ignores(
        self, repo: Path, tmp_path: Path
    ) -> None:
        path = build_layout("separate-git-dir", repo, tmp_path)
        _write_project_config_yaml(path, MERGE_FALSE)
        result = _init("proj", "--path", path, "--no-onboarding")
        assert result.exit_code == 1
        assert "is not read for the merge check" in result.output

    @pytest.mark.parametrize("layout", NO_MAIN_CHECKOUT)
    @pytest.mark.parametrize(
        ("content", "report"),
        [("pr:\n  tool: gh\n", "unset:"), (MERGE_FALSE, "pr.auto_merge: false")],
    )
    def test_init_committed_config_without_main_checkout_registers(
        self, repo: Path, tmp_path: Path, layout: str, content: str, report: str
    ) -> None:
        _write_project_config_yaml(repo, content)
        git_in(repo, "add", MERGE_CONFIG)
        git_in(repo, "commit", "-m", "merge setting")
        path = build_layout(layout, repo, tmp_path)
        result = _init("proj", "--path", path, "--no-onboarding")
        assert result.exit_code == 0, result.output
        assert report in result.output
        assert "proj" in load_clients()

    # --- opting in to auto-merge -------------------------------------------

    def test_init_auto_merge_verified_writes_true(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        _script_handoff(gh)
        gh.reply(
            *_PR_LIST,
            stdout='[{"autoMergeRequest":{"mergeMethod":"SQUASH"},"number":9}]',
        )
        result = _init("proj", "--path", repo, "--no-onboarding", "--auto-merge")
        assert result.exit_code == 0, result.output
        assert (repo / MERGE_CONFIG).read_text() == MERGE_TRUE
        assert "pr.auto_merge: true (cw may arm auto-merge)" in result.output
        assert "can push and merge: alice, bob" in result.output
        assert "PR #9 already has auto-merge armed" in result.output
        assert gh.argvs() == [
            ["gh", "repo", "view", "--json", "nameWithOwner,viewerPermission"],
            [
                "gh",
                "api",
                "--paginate",
                "repos/acme/widgets/collaborators?per_page=100",
                "--jq",
                ".[] | select(.permissions.push) | .login",
            ],
            ["gh", "pr", "list", "--json", "number,autoMergeRequest"],
        ]
        assert gh.lock_snapshots == [()] * 3
        assert {record.timeout for record in gh.records} == {30}
        assert {record.cwd for record in gh.records} == {repo.resolve()}

        undone = _init("proj", "--remove")
        assert undone.exit_code == 0, undone.output
        assert not (repo / MERGE_CONFIG).exists()

    @pytest.mark.parametrize(
        ("prefix", "reply", "fact"),
        [
            pytest.param(
                _REPO_VIEW,
                {"stdout": '{"nameWithOwner":"acme/widgets","viewerPermission":null}'},
                "viewer permission",
                id="permission-unreadable",
            ),
            pytest.param(
                _REPO_VIEW,
                {"returncode": 4, "stderr": "please run: gh auth login"},
                "please run: gh auth login",
                id="unauthenticated",
            ),
            pytest.param(
                _COLLABORATORS,
                {"returncode": 1, "stderr": "gh: Must have push access (HTTP 403)"},
                "collaborators with push (gh: Must have push access",
                id="collaborators-refused",
            ),
            pytest.param(
                _COLLABORATORS,
                {"stdout": ""},
                "no collaborator with push access",
                id="no-collaborators",
            ),
            pytest.param(
                _PR_LIST,
                {"returncode": 1},
                "auto-merge is off for the PR (gh exited 1)",
                id="pr-list-fails",
            ),
            pytest.param(
                _PR_LIST,
                {"stdout": '[{"number":7}]'},
                "unexpected pull request list",
                id="auto-merge-key-missing",
            ),
            pytest.param(
                _PR_LIST,
                {"stdout": "not json"},
                "unexpected pull request list",
                id="pr-list-garbled",
            ),
            pytest.param(
                (), {"raises": FileNotFoundError("gh")}, "not installed", id="gh-absent"
            ),
            pytest.param(
                _PR_LIST,
                {"raises": subprocess.TimeoutExpired(["gh"], 30)},
                "gh did not finish",
                id="timeout",
            ),
        ],
    )
    def test_init_auto_merge_unverified_keeps_false_and_exits_nonzero(
        self,
        repo: Path,
        gh: FakeGhCli,
        prefix: tuple[str, ...],
        reply: dict[str, Any],
        fact: str,
    ) -> None:
        if prefix:
            _script_handoff(gh)
        gh.reply(*prefix, **reply)
        result = _init("proj", "--path", repo, "--no-onboarding", "--auto-merge")
        assert result.exit_code == 1
        assert fact in result.output
        assert "gh auth login with an account that has push access" in result.output
        assert "cw init proj --remove" in result.output
        assert (repo / MERGE_CONFIG).read_text() == MERGE_FALSE
        assert "proj" in load_clients()

    @pytest.mark.parametrize(
        ("extra", "tail"),
        [
            (("--no-onboarding",), " --no-onboarding"),
            ((), ""),
            (("--branch", "develop"), " --branch develop"),
        ],
    )
    def test_init_unverified_remedy_is_the_full_rerun_command(
        self, repo: Path, gh: FakeGhCli, extra: tuple[str, ...], tail: str
    ) -> None:
        gh.reply("repo", "view", returncode=1, stderr="no auth")
        result = _init("proj", "--path", repo, "--auto-merge", *extra)
        assert result.exit_code == 1
        rerun = f"cw init proj --path {shlex.quote(str(repo))} --auto-merge{tail}"
        assert f"cw init proj --remove and {rerun}, or edit " in result.output

    def test_init_unverified_existing_value_offers_only_a_hand_edit(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        gh.reply("repo", "view", returncode=1, stderr="no auth")
        _write_project_config_yaml(repo, MERGE_FALSE)
        result = _init("proj", "--path", repo, "--no-onboarding", "--auto-merge")
        assert result.exit_code == 1
        assert f"Then edit {repo / MERGE_CONFIG} by hand." in result.output
        assert "--remove" not in result.output

    @pytest.mark.parametrize("relpath", [".mcp.json", ".claude/settings.json"])
    def test_init_unreadable_onboarding_file_warns_and_continues(
        self, repo: Path, relpath: str
    ) -> None:
        (repo / relpath).mkdir(parents=True)

        for args in (("--path", repo), ("--onboard-only",)):
            result = _init("proj", *args)

            assert result.exit_code == 0, result.output
            assert f"in {repo / relpath}, cw left it unchanged" in result.output
            assert (repo / relpath).is_dir()
        assert (repo / ".claude" / "CLAUDE.md").is_file()

    def test_init_true_write_failure_stays_false_and_exits_nonzero(
        self, repo: Path, gh: FakeGhCli, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _script_handoff(gh)

        def _full(*_args: object, **_kwargs: object) -> bytes:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr("cw.setup_record.replace_merge_default", _full)
        result = _init("proj", "--path", repo, "--no-onboarding", "--auto-merge")
        assert result.exit_code == 1
        assert "pr.auto_merge stays false" in result.output
        assert (repo / MERGE_CONFIG).read_text() == MERGE_FALSE
        assert _init("proj", "--remove").exit_code == 0
        assert not (repo / MERGE_CONFIG).exists()

    @pytest.mark.parametrize("passing", [True, False])
    def test_init_auto_merge_leaves_existing_value(
        self, repo: Path, gh: FakeGhCli, passing: bool
    ) -> None:
        if passing:
            _script_handoff(gh)
        _write_project_config_yaml(repo, MERGE_FALSE)
        result = _init("proj", "--path", repo, "--no-onboarding", "--auto-merge")
        assert result.exit_code == (0 if passing else 1)
        assert "was not applied" in result.output
        assert (repo / MERGE_CONFIG).read_text() == MERGE_FALSE

    @pytest.mark.parametrize("flags", [(), ("--no-auto-merge",)])
    def test_init_without_auto_merge_makes_no_gh_call(
        self, repo: Path, gh: FakeGhCli, flags: tuple[str, ...]
    ) -> None:
        assert _init("proj", "--path", repo, *flags).exit_code == 0
        assert gh.calls == []

    @pytest.mark.parametrize("answer", ["", "y"])
    def test_init_interactive_asks_and_defaults_to_human(
        self, repo: Path, gh: FakeGhCli, answer: str
    ) -> None:
        _script_handoff(gh)
        result = _init("--no-onboarding", answers=f"proj\n{repo}\nmain\n{answer}\n")
        assert result.exit_code == 0, result.output
        assert "Let cw arm auto-merge (unattended merge)? [y/N]" in result.output
        want = MERGE_TRUE if answer else MERGE_FALSE
        assert (repo / MERGE_CONFIG).read_text() == want
        assert len(gh.calls) == (3 if answer else 0)

    def test_init_flag_answers_the_prompt(self, repo: Path) -> None:
        result = _init(
            "--no-onboarding", "--no-auto-merge", answers=f"proj\n{repo}\nmain\n"
        )
        assert result.exit_code == 0, result.output
        assert "unattended merge" not in result.output

    def test_init_repo_repaired_after_the_first_look_stays_false(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The handoff check was skipped, so ``true`` is never written unverified."""
        real = MergeDefaultSetup.inspect
        first = [MergeDefault(MergeOutcome.FAILED, cause="x", fix="y")]
        monkeypatch.setattr(
            MergeDefaultSetup, "inspect", lambda s: first.pop() if first else real(s)
        )
        result = _init("proj", "--path", repo, "--no-onboarding", "--auto-merge")
        assert result.exit_code == 1
        assert "the merge handoff was not verified" in result.output
        assert (repo / MERGE_CONFIG).read_text() == MERGE_FALSE

    def test_init_from_a_worktree_names_its_own_uncommitted_config(
        self, repo: Path, tmp_path: Path
    ) -> None:
        wt = tmp_path / "wt"
        git_in(repo, "worktree", "add", "-b", "x", str(wt))
        _write_project_config_yaml(wt, MERGE_TRUE)
        result = _init("proj", "--path", wt, "--no-onboarding")
        assert result.exit_code == 0, result.output
        assert f"note: {wt.resolve() / MERGE_CONFIG} is not committed" in result.output
        assert (repo / MERGE_CONFIG).read_text() == MERGE_FALSE

    def test_init_auto_merge_asks_nothing_about_an_unknown_repository(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        gh.reply(*_PR_LIST, stdout="[]")
        _init("proj", "--path", repo, "--no-onboarding", "--auto-merge")
        assert [argv[1:3] for argv in gh.argvs()] == [["repo", "view"], ["pr", "list"]]

    def test_init_asks_only_when_the_answer_would_be_used(self, repo: Path) -> None:
        by_name = _init("one", "--path", repo, "--no-onboarding")
        shared = _init("--no-onboarding", answers=f"two\n{repo}\nmain\n")
        assert (by_name.exit_code, shared.exit_code) == (0, 0)
        assert "unattended merge" not in by_name.output + shared.output

    # --- recording and --remove --------------------------------------------

    def test_init_onboard_only_never_writes_merge_default(self, repo: Path) -> None:
        init_client("proj", repo)
        result = _init("proj", "--onboard-only")
        assert result.exit_code == 0, result.output
        assert (repo / ".mcp.json").exists()
        assert not (repo / MERGE_CONFIG).exists()

    def test_init_second_run_has_no_diff(self, repo: Path) -> None:
        assert _init("proj", "--path", repo).exit_code == 0
        files = [p for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts]
        before = {p: p.read_bytes() for p in [*files, record_path("proj")]}
        assert _init("proj", "--onboard-only").exit_code == 0
        assert {p: p.read_bytes() for p in before} == before

    def test_init_second_onboard_only_then_remove_restores_first_baseline(
        self, repo: Path, user_settings: Path
    ) -> None:
        user_settings.write_text('{"permissions": {"allow": ["Bash(ls:*)"]}}')
        (repo / ".mcp.json").write_text('{"mcpServers": {}}')
        before = self._registry()
        assert _init("proj", "--path", repo).exit_code == 0
        assert _init("proj", "--onboard-only").exit_code == 0
        result = _init("proj", "--remove")
        assert result.exit_code == 0, result.output
        assert user_settings.read_text() == '{"permissions": {"allow": ["Bash(ls:*)"]}}'
        assert (repo / ".mcp.json").read_text() == '{"mcpServers": {}}'
        left = [p.name for p in (repo / ".claude").iterdir()]
        assert left == []
        assert (self._registry() or b"") == (before or b"")
        assert not record_path("proj").exists()

    @pytest.mark.parametrize("original", ['{"permissions": {"allow": []}}', None])
    def test_init_then_remove_keeps_a_symlinked_user_settings_file(
        self, repo: Path, user_settings: Path, tmp_path: Path, original: str | None
    ) -> None:
        """``None`` is a dangling link into a directory that does not exist."""
        target = tmp_path / "dotfiles" / "settings.json"
        if original is not None:
            target.parent.mkdir()
            target.write_text(original)
        user_settings.unlink(missing_ok=True)
        user_settings.symlink_to(target)

        result = _init("proj", "--path", repo)
        assert result.exit_code == 0, result.output
        assert user_settings.is_symlink()
        assert "Bash(cw:*)" in target.read_text()

        undone = _init("proj", "--remove")
        assert undone.exit_code == 0, undone.output
        assert user_settings.is_symlink()
        assert user_settings.readlink() == target
        assert (target.read_text() if target.exists() else None) == original

    def test_init_dangling_user_settings_link_it_cannot_write_is_left(
        self, repo: Path, user_settings: Path, tmp_path: Path
    ) -> None:
        locked = tmp_path / "locked"
        locked.mkdir(mode=0o500)
        user_settings.unlink(missing_ok=True)
        user_settings.symlink_to(locked / "dotfiles" / "settings.json")

        result = _init("proj", "--path", repo)

        assert result.exit_code == 0, result.output
        assert f"in {user_settings}, cw left it unchanged" in result.output
        assert user_settings.is_symlink()
        assert _init("proj", "--remove").exit_code == 0
        assert user_settings.is_symlink()

    def test_init_remove_restores_clients_yaml_bytes(
        self, repo: Path, tmp_path: Path
    ) -> None:
        text = (
            "clients:\n"
            f"    one:\n        workspace_path: {tmp_path}\n"
            "        auto_purposes:\n            - impl\n"
            "    # about two\n"
            f"    two:\n        workspace_path: {tmp_path}  # here\n"
        )
        clients_file().parent.mkdir(parents=True, exist_ok=True)
        clients_file().write_text(text)
        assert _init("proj", "--path", repo, "--no-onboarding").exit_code == 0
        assert clients_file().read_text() != text
        assert _init("proj", "--remove").exit_code == 0
        assert clients_file().read_text() == text

    def test_init_remove_keeps_client_written_between_write_and_seal(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = MergeDefaultSetup.after_write

        def _racing(setup: MergeDefaultSetup, data: bytes) -> None:
            with clients_file().open("a") as handle:
                handle.write(f"  late:\n    workspace_path: {tmp_path}\n")
            real(setup, data)

        monkeypatch.setattr(MergeDefaultSetup, "after_write", _racing)
        assert _init("proj", "--path", repo, "--no-onboarding").exit_code == 0
        assert set(load_clients()) >= {"proj", "late"}
        result = _init("proj", "--remove")
        assert result.exit_code == 0, result.output
        assert "formatting may be normalized" in result.output
        assert "late" in load_clients()
        assert "proj" not in load_clients()

    def test_init_remove_after_the_entry_was_deleted_by_hand(
        self, repo: Path, tmp_path: Path
    ) -> None:
        assert _init("proj", "--path", repo, "--no-onboarding").exit_code == 0
        text = f"clients:\n  mine:\n    workspace_path: {tmp_path}\n"
        clients_file().write_text(text)
        result = _init("proj", "--remove")
        assert result.exit_code == 0, result.output
        assert "proj is already gone from it" in result.output
        assert clients_file().read_text() == text
        assert not (repo / MERGE_CONFIG).exists()

    def test_init_remove_leaves_other_client_untouched(
        self, repo: Path, make_git_repo: Callable[[str], Path]
    ) -> None:
        other = make_git_repo("other")
        assert _init("proj", "--path", repo).exit_code == 0
        assert _init("other", "--path", other).exit_code == 0
        files = [other / MERGE_CONFIG, other / ".mcp.json", record_path("other")]
        before = [path.read_bytes() for path in files]
        assert _init("proj", "--remove").exit_code == 0
        assert [path.read_bytes() for path in files] == before
        assert "other" in load_clients()
        assert "proj" not in load_clients()

    def test_init_remove_refuses_queue_rows(self, repo: Path) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        assert _init("proj", "--path", repo).exit_code == 0
        save_dev_queue(
            DevQueueStore(tasks=[TicketTask(ticket_id="T-9", client="proj")])
        )
        for flags in ((), ("--dry-run",)):
            result = _init("proj", "--remove", *flags)
            assert result.exit_code == 1
            assert "still has dev-queue rows: T-9" in result.output
        assert (repo / MERGE_CONFIG).exists()

    @pytest.mark.parametrize("ended", [False, True])
    def test_init_remove_refuses_live_session(
        self, repo: Path, tmp_path: Path, tmp_config_dir: Path, ended: bool
    ) -> None:
        assert _init("proj", "--path", repo).exit_code == 0
        status = SessionStatus.COMPLETED if ended else SessionStatus.ACTIVE
        _seed_daemon_session(tmp_path, tmp_config_dir, client="proj", status=status)
        state = load_state()
        theirs = {"id": "other001", "name": "other/x", "client": "other"}
        live = {"status": SessionStatus.ACTIVE}
        state.sessions.append(state.sessions[0].model_copy(update=theirs | live))
        save_state(state)
        result = _init("proj", "--remove")
        assert result.exit_code == (0 if ended else 1)
        assert ("sessions that have not ended" in result.output) is not ended
        assert (repo / MERGE_CONFIG).exists() is not ended

    def test_init_remove_dry_run_changes_nothing(
        self, repo: Path, tmp_path: Path
    ) -> None:
        assert _init("proj", "--path", repo).exit_code == 0

        def _tree() -> dict[Path, bytes]:
            return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

        before = _tree()
        preview = _init("proj", "--remove", "--dry-run")
        assert preview.exit_code == 0, preview.output
        assert _tree() == before
        done = _init("proj", "--remove")
        assert f"delete: {repo.resolve() / MERGE_CONFIG}" in preview.output
        assert preview.output.splitlines()[1:] == done.output.splitlines()[1:]

    def test_init_remove_unknown_client_fails(self) -> None:
        result = _init("nobody", "--remove")
        assert result.exit_code == 1
        assert "'nobody' not found, and there is no setup record" in result.output

    def test_init_remove_emits_no_event(self, repo: Path) -> None:
        assert _init("proj", "--path", repo).exit_code == 0
        before = read_events()
        assert _init("proj", "--remove").exit_code == 0
        assert read_events() == before

    @pytest.mark.parametrize(
        ("flags", "message"),
        [
            (("--remove", "--onboard-only"), "mutually exclusive"),
            (("--remove", "--no-onboarding"), "mutually exclusive"),
            (("--remove", "--record-before", "a"), "mutually exclusive"),
            (("--record-before", "a", "--record-after", "a"), "mutually exclusive"),
            (("--dry-run",), "--dry-run needs --remove"),
            (("--remove", "--auto-merge"), "cannot be used with --remove"),
            (("--onboard-only", "--no-auto-merge"), "cannot be used with --onboard"),
        ],
    )
    def test_init_remove_rejects_conflicting_flags(
        self, repo: Path, flags: tuple[str, ...], message: str
    ) -> None:
        init_client("proj", repo)
        result = _init("proj", *flags)
        assert result.exit_code == 1
        assert message in result.output
        assert "proj" in load_clients()

    @pytest.mark.parametrize(
        "flags", [("--remove",), ("--record-before", "a"), ("--record-after", "a")]
    )
    def test_init_mode_flags_need_a_name(self, flags: tuple[str, ...]) -> None:
        result = _init(*flags)
        assert result.exit_code == 1
        assert f"Name is required with {flags[0]}" in result.output

    def test_init_record_flags_round_trip(self, repo: Path) -> None:
        init_client("proj", repo)
        paths = [repo / "a.md", repo / "b.md"]
        before = _init("proj", "--record-before", paths[0], "--record-before", paths[1])
        assert f"captured: {paths[1]}" in before.output
        paths[0].write_text("setup")
        after = _init("proj", "--record-after", paths[0], "--record-after", paths[1])
        assert f"recorded: {paths[0]}" in after.output
        assert f"unchanged: {paths[1]}" in after.output
        assert _init("proj", "--remove").exit_code == 0
        assert not paths[0].exists()
        assert "proj" in load_clients()


# ---------------------------------------------------------------------------
# TestDevQueueRefreshAll
# ---------------------------------------------------------------------------


class TestDevQueueRefreshAll:
    """Tests for `cw dev-queue refresh-all`."""

    def test_refresh_all_runs_fast_forward_for_each_client(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """fast_forward_main called once per configured client, exit 0."""
        ws_a = tmp_path / "ws-a"
        ws_a.mkdir()
        ws_b = tmp_path / "ws-b"
        ws_b.mkdir()
        write_clients_yaml(
            ClientSpec("client-a", str(ws_a)), ClientSpec("client-b", str(ws_b))
        )

        called_clients: list[str] = []

        def _mock_ff(client: object, **_kwargs: object) -> tuple[str, str]:
            from cw.models import ClientConfig

            assert isinstance(client, ClientConfig)
            called_clients.append(client.name)
            return (
                "sha1sha1sha1sha1sha1sha1sha1sha1sha1sha1",
                "sha2sha2sha2sha2sha2sha2sha2sha2sha2sha2",
            )

        monkeypatch.setattr("cw.cli.dev_queue.tasks.fast_forward_main", _mock_ff)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "refresh-all"])
        assert result.exit_code == 0, result.output
        assert set(called_clients) == {"client-a", "client-b"}

    def test_refresh_all_keeps_the_untimed_pull(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2910: only the tick path switches to a local merge; the operator
        command keeps ``pull --ff-only`` (default ``fetch_first``), untimed."""
        ws = tmp_path / "ws"
        ws.mkdir()
        write_clients_yaml(ClientSpec("client-a", str(ws)))
        seen: list[dict[str, object]] = []

        def _mock_ff(_client: object, **kwargs: object) -> tuple[str, str]:
            seen.append(kwargs)
            return ("a" * 40, "a" * 40)

        monkeypatch.setattr("cw.cli.dev_queue.tasks.fast_forward_main", _mock_ff)

        result = CliRunner().invoke(main, ["dev-queue", "refresh-all"])

        assert result.exit_code == 0, result.output
        assert seen == [{"ignore_untracked": True}]

    def test_refresh_all_prints_already_up_to_date_when_same_sha(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Same before/after SHA → 'already up to date' in output."""
        ws = tmp_path / "ws"
        ws.mkdir()
        write_clients_yaml(ClientSpec("my-client", str(ws)))

        monkeypatch.setattr(
            "cw.cli.dev_queue.tasks.fast_forward_main",
            lambda _c, **_kw: (
                "abc123def456abc123def456abc123def456abc1",
                "abc123def456abc123def456abc123def456abc1",
            ),
        )

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "refresh-all"])
        assert result.exit_code == 0
        assert "already up to date" in result.output.lower()

    def test_refresh_all_prints_updated_sha_when_changed(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Different before/after SHA → output shows both SHAs."""
        ws = tmp_path / "ws"
        ws.mkdir()
        write_clients_yaml(ClientSpec("my-client", str(ws)))

        monkeypatch.setattr(
            "cw.cli.dev_queue.tasks.fast_forward_main",
            lambda _c, **_kw: (
                "oldsha1oldsha1oldsha1oldsha1oldsha1oldsh",
                "newsha2newsha2newsha2newsha2newsha2newsh",
            ),
        )

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "refresh-all"])
        assert result.exit_code == 0
        assert "oldsha1" in result.output
        assert "newsha2" in result.output

    def test_refresh_all_continues_on_one_client_failure(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """WorktreeError for one client → other client still called, exit non-zero."""
        from cw.exceptions import WorktreeError

        ws_a = tmp_path / "ws-a"
        ws_a.mkdir()
        ws_b = tmp_path / "ws-b"
        ws_b.mkdir()
        write_clients_yaml(
            ClientSpec("client-a", str(ws_a)), ClientSpec("client-b", str(ws_b))
        )

        called_clients: list[str] = []

        def _mock_ff(client: object, **_kwargs: object) -> tuple[str, str]:
            from cw.models import ClientConfig

            assert isinstance(client, ClientConfig)
            called_clients.append(client.name)
            if client.name == "client-a":
                msg = "ff failed"
                raise WorktreeError(msg)
            return ("aaa", "bbb")

        monkeypatch.setattr("cw.cli.dev_queue.tasks.fast_forward_main", _mock_ff)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "refresh-all"])
        assert result.exit_code == 1
        assert "client-b" in called_clients
        assert "client-a" in called_clients

    def test_refresh_all_emits_no_events(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """refresh-all does NOT emit ticket.needs_sync events."""
        from cw.events import read_events as _read_events
        from cw.models import OrchestratorEventType

        ws = tmp_path / "ws"
        ws.mkdir()
        write_clients_yaml(ClientSpec("my-client", str(ws)))

        monkeypatch.setattr(
            "cw.cli.dev_queue.tasks.fast_forward_main",
            lambda _c, **_kw: ("aaa", "bbb"),
        )

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "refresh-all"])
        assert result.exit_code == 0, result.output

        events = _read_events(
            consumer="test-refresh-no-events",
            event_types=[OrchestratorEventType.TICKET_NEEDS_SYNC],
        )
        assert len(events) == 0

    def test_refresh_all_skips_missing_workspace_client(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """MissingWorkspaceError for one client -> SKIP line on stderr.

        Other clients should still be called.
        """
        from cw.exceptions import MissingWorkspaceError

        ws_b = tmp_path / "ws-b"
        ws_b.mkdir()
        write_clients_yaml(
            ClientSpec("client-a", str(tmp_path / "nonexistent")),
            ClientSpec("client-b", str(ws_b)),
        )

        called_clients: list[str] = []

        def _mock_ff(client: object, **_kwargs: object) -> tuple[str, str]:
            from cw.models import ClientConfig

            assert isinstance(client, ClientConfig)
            called_clients.append(client.name)
            if client.name == "client-a":
                msg = "workspace missing for client-a"
                raise MissingWorkspaceError(msg)
            return ("aaa", "bbb")

        monkeypatch.setattr("cw.cli.dev_queue.tasks.fast_forward_main", _mock_ff)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "refresh-all"])
        assert "client-a" in called_clients
        assert "client-b" in called_clients
        assert "SKIP" in result.output

    def test_refresh_all_missing_workspace_does_not_set_exit_1(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Missing workspace alone -> exit code 0."""
        from cw.exceptions import MissingWorkspaceError

        ws = tmp_path / "nonexistent"
        write_clients_yaml(ClientSpec("client-a", str(ws)))

        def _mock_ff(client: object, **_kwargs: object) -> tuple[str, str]:
            msg = "workspace missing for client-a"
            raise MissingWorkspaceError(msg)

        monkeypatch.setattr("cw.cli.dev_queue.tasks.fast_forward_main", _mock_ff)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "refresh-all"])
        assert result.exit_code == 0

    def test_refresh_all_missing_workspace_mixed_with_real_failure(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One missing workspace (soft skip) + one real WorktreeError.

        Expects exit 1 and both SKIP and ERROR messages printed.
        """
        from cw.exceptions import MissingWorkspaceError, WorktreeError

        ws_c = tmp_path / "ws-c"
        ws_c.mkdir()
        write_clients_yaml(
            ClientSpec("client-a", str(tmp_path / "nonexistent")),
            ClientSpec("client-b", str(tmp_path / "ws-b")),
            ClientSpec("client-c", str(ws_c)),
        )

        def _mock_ff(client: object, **_kwargs: object) -> tuple[str, str]:
            from cw.models import ClientConfig

            assert isinstance(client, ClientConfig)
            if client.name == "client-a":
                msg = "workspace missing for client-a"
                raise MissingWorkspaceError(msg)
            if client.name == "client-b":
                msg = "ff failed"
                raise WorktreeError(msg)
            return ("aaa", "bbb")

        monkeypatch.setattr("cw.cli.dev_queue.tasks.fast_forward_main", _mock_ff)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "refresh-all"])
        assert result.exit_code == 1
        assert "SKIP" in result.output
        assert "ERROR" in result.output


# ---------------------------------------------------------------------------
# TestDevQueueAddTimeout (GitHub issue #265; option removed with the
# process-kill timeouts)
# ---------------------------------------------------------------------------


class TestDevQueueAddTimeout:
    """The ``--timeout`` flag was removed from ``cw dev-queue add`` along
    with the process-kill timeouts; ``headless_timeout_override`` survives on
    the model as a deprecated-inert persisted-compat field only."""

    def test_dev_queue_add_rejects_removed_timeout_flag(
        self, tmp_config_dir: Path
    ) -> None:
        """--timeout is no longer an accepted option and nothing is enqueued."""
        from cw.dev_queue import load_dev_queue

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "add",
                "GEN-123",
                "--client",
                "client-a",
                "--timeout",
                "5400",
            ],
        )
        assert result.exit_code != 0
        assert "--timeout" in result.output

        store = load_dev_queue()
        assert not any(t.ticket_id == "GEN-123" for t in store.tasks)

    def test_dev_queue_add_no_timeout_override(self, tmp_config_dir: Path) -> None:
        """A plain add leaves the deprecated headless_timeout_override at None."""
        from cw.dev_queue import load_dev_queue

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "add", "GEN-456", "--client", "client-b"],
        )
        assert result.exit_code == 0, result.output

        store = load_dev_queue()
        task = next((t for t in store.tasks if t.ticket_id == "GEN-456"), None)
        assert task is not None
        assert task.headless_timeout_override is None


# ---------------------------------------------------------------------------
# TestDevQueueAddTicketIdValidation (GitHub issue #1129)
# ---------------------------------------------------------------------------


class TestDevQueueAddTicketIdValidation:
    """A malformed ticket_id is rejected at ``cw dev-queue add`` admission
    with a clean ClickException message, not a raw pydantic traceback."""

    def test_dev_queue_add_rejects_ticket_id_with_slash(
        self, tmp_config_dir: Path
    ) -> None:
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "add", "foo/bar", "--client", "client-a"]
        )
        assert result.exit_code != 0
        assert "Traceback" not in result.output
        assert "foo/bar" in result.output

    def test_dev_queue_add_rejects_ticket_id_with_leading_dash(
        self, tmp_config_dir: Path
    ) -> None:
        # `--` stops Click's own option parsing so `-x` reaches TicketTask
        # construction instead of being intercepted as an unrecognized
        # option (Click would otherwise reject it before the validator
        # under test ever runs).
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "add", "--client", "client-a", "--", "-x"]
        )
        assert result.exit_code != 0
        assert "Traceback" not in result.output
        assert "-x" in result.output

    def test_dev_queue_add_rejects_ticket_id_with_dot_dot(
        self, tmp_config_dir: Path
    ) -> None:
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "add", "1..2", "--client", "client-a"]
        )
        assert result.exit_code != 0
        assert "Traceback" not in result.output
        assert "1..2" in result.output

    def test_dev_queue_add_accepts_normal_ticket_id(self, tmp_config_dir: Path) -> None:
        """Regression: a well-formed ticket_id still enqueues successfully."""
        from cw.dev_queue import load_dev_queue

        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "add", "GEN-123", "--client", "client-a"]
        )
        assert result.exit_code == 0, result.output

        store = load_dev_queue()
        task = next((t for t in store.tasks if t.ticket_id == "GEN-123"), None)
        assert task is not None

    def test_dev_queue_add_rejected_ticket_not_persisted(
        self, tmp_config_dir: Path
    ) -> None:
        from cw.dev_queue import load_dev_queue

        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "add", "foo/bar", "--client", "client-a"]
        )
        assert result.exit_code != 0

        store = load_dev_queue()
        assert all(t.ticket_id != "foo/bar" for t in store.tasks)


class TestDevQueueAddSignoff:
    """Tests for ``--signoff`` flag on ``cw dev-queue add`` (RFC 0007 Phase 3, #990)."""

    def test_dev_queue_add_signoff_operator_flag(self, tmp_config_dir: Path) -> None:
        """--signoff operator sets TicketTask.signoff on the created task."""
        from cw.dev_queue import load_dev_queue

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "add",
                "GEN-990",
                "--client",
                "client-a",
                "--signoff",
                "operator",
            ],
        )
        assert result.exit_code == 0, result.output

        store = load_dev_queue()
        task = next((t for t in store.tasks if t.ticket_id == "GEN-990"), None)
        assert task is not None
        assert task.signoff == "operator"

    def test_dev_queue_add_signoff_invalid_choice_rejected(
        self, tmp_config_dir: Path
    ) -> None:
        """An unrecognized --signoff value is rejected by click.Choice."""
        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "add",
                "GEN-991",
                "--client",
                "client-a",
                "--signoff",
                "bogus",
            ],
        )
        assert result.exit_code != 0

    def test_dev_queue_add_default_signoff_none(self, tmp_config_dir: Path) -> None:
        """Without --signoff, TicketTask.signoff defaults to None."""
        from cw.dev_queue import load_dev_queue

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "add", "GEN-992", "--client", "client-a"],
        )
        assert result.exit_code == 0, result.output

        store = load_dev_queue()
        task = next((t for t in store.tasks if t.ticket_id == "GEN-992"), None)
        assert task is not None
        assert task.signoff is None


class TestDevQueueAddEverSpawned:
    """``cw dev-queue add`` seeds ever_spawned=False (v33, GitHub #1631)."""

    def test_dev_queue_add_seeds_ever_spawned_false(self, tmp_config_dir: Path) -> None:
        """The model default is True (fail-open for rows of unknown history);
        this is the one construction site with positive proof the row has
        never spawned, so it overrides to False. A dropped kwarg here would
        silently reopen #1631's gap for every brand-new task."""
        from cw.dev_queue import load_dev_queue

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "add", "GEN-1631", "--client", "client-a"],
        )
        assert result.exit_code == 0, result.output

        store = load_dev_queue()
        task = next((t for t in store.tasks if t.ticket_id == "GEN-1631"), None)
        assert task is not None
        assert task.ever_spawned is False


class TestDevQueueAddHoldFinalize:
    """Tests for ``--hold-finalize`` on ``cw dev-queue add`` (RFC 0011 A3, #1160)."""

    def test_dev_queue_add_hold_finalize_flag_sets_manual(
        self, tmp_config_dir: Path
    ) -> None:
        """--hold-finalize translates the boolean flag to hold_finalize='manual'."""
        from cw.dev_queue import load_dev_queue

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "add",
                "GEN-1160",
                "--client",
                "client-a",
                "--hold-finalize",
            ],
        )
        assert result.exit_code == 0, result.output

        store = load_dev_queue()
        task = next((t for t in store.tasks if t.ticket_id == "GEN-1160"), None)
        assert task is not None
        assert task.hold_finalize == "manual"

    def test_dev_queue_add_default_hold_finalize_none(
        self, tmp_config_dir: Path
    ) -> None:
        """Without the flag, TicketTask.hold_finalize defaults to None."""
        from cw.dev_queue import load_dev_queue

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "add", "GEN-1161", "--client", "client-a"],
        )
        assert result.exit_code == 0, result.output

        store = load_dev_queue()
        task = next((t for t in store.tasks if t.ticket_id == "GEN-1161"), None)
        assert task is not None
        assert task.hold_finalize is None


# ---------------------------------------------------------------------------
# TestSpawnCloseTaskCancellation — issue #317
# ---------------------------------------------------------------------------


class TestSpawnCloseTaskCancellation:
    """_spawn_close_impl must atomically CANCEL the owning RUNNING TicketTask."""

    def _make_daemon_session(
        self, tmp_path: Path, sess_id: str = "close-sess-1"
    ) -> Session:
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        sess = _make_daemon_session(
            id=sess_id,
            name=f"test-client/auto-dev/{sess_id}",
            client="test-client",
            workspace_path=workspace,
            surface_ref="fake-ref",
            worktree_path=None,
            started_at=datetime.now(UTC),
        )
        state = load_state()
        state.sessions.append(sess)
        save_state(state)
        return sess

    def test_spawn_close_cancels_running_task(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """DAEMON session + RUNNING task with session_id → after close → CANCELLED."""
        from cw.cli.spawn import _spawn_close_impl
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        sess = self._make_daemon_session(tmp_path)
        task = TicketTask(
            ticket_id="CLOSE-1",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id=sess.id,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        daemon = FakeNativeDaemonClient()
        _spawn_close_impl(session_id=sess.id, native_daemon=daemon)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "CLOSE-1")
        assert t.status == QueueItemStatus.CANCELLED
        assert t.session_id is None

    def test_spawn_close_without_surface_cancels_task(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Closing a worker cancels its task even without a surface."""
        from cw.cli.spawn import _spawn_close_impl
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        workspace = tmp_path / "workspace2"
        workspace.mkdir(parents=True, exist_ok=True)
        sess = Session(
            id="user-close-sess",
            name="test-client/auto-dev/user-close-sess",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            workspace_path=workspace,
            status=SessionStatus.ACTIVE,
            surface_ref=None,
        )
        state = load_state()
        state.sessions.append(sess)
        save_state(state)

        task = TicketTask(
            ticket_id="USER-CLOSE-1",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id=sess.id,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        daemon = FakeNativeDaemonClient()
        _spawn_close_impl(session_id=sess.id, native_daemon=daemon)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "USER-CLOSE-1")
        assert t.status == QueueItemStatus.CANCELLED

    def test_spawn_close_no_task_for_session_is_ok(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """DAEMON session with no matching task → close succeeds without error."""
        from cw.cli.spawn import _spawn_close_impl
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore
        from cw.native_daemon import FakeNativeDaemonClient

        sess = self._make_daemon_session(tmp_path, sess_id="no-task-sess")
        save_dev_queue(DevQueueStore(tasks=[]))

        daemon = FakeNativeDaemonClient()
        # Should not raise.
        _spawn_close_impl(session_id=sess.id, native_daemon=daemon)

        state = load_state()
        updated = next(s for s in state.sessions if s.id == sess.id)
        assert updated.status == SessionStatus.COMPLETED


class TestSessionsLockTimeoutCli:
    """A held ``.sessions.lock`` surfaces as a clean Click error, not a hang (#2491).

    Every command here reaches a ``bounded=True`` site: ``spawn close``/
    ``spawn complete`` via ``cli/spawn.py``, ``done`` via
    ``session.done_session``, ``doctor --reap <SESSION>`` via
    ``_reap_session_by_selector(bounded=True)``. ``list``/``status`` take no
    sessions lock at all (#2938, ``tests/test_cli_read_path.py``).
    """

    @pytest.mark.parametrize(
        "argv",
        [
            ["spawn", "close", "--confirmed-dead", "close-sess-1"],
            ["spawn", "complete", "close-sess-1", "--status", "shipped"],
            ["doctor", "--reap", "close-sess-1"],
        ],
        ids=["spawn-close", "spawn-complete", "doctor-reap"],
    )
    def test_command_exits_nonzero_with_actionable_error(
        self,
        held_sessions_lock: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        argv: list[str],
    ) -> None:
        monkeypatch.setenv(SESSIONS_LOCK_TIMEOUT_ENV, "0.2")
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        save_state(
            CwState(
                sessions=[
                    _make_daemon_session(
                        id="close-sess-1",
                        name="test-client/auto-dev/close-sess-1",
                        client="test-client",
                        workspace_path=workspace,
                        surface_ref="fake-ref",
                        worktree_path=None,
                        started_at=datetime.now(UTC),
                    )
                ]
            )
        )

        result = CliRunner().invoke(main, argv)

        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)  # ClickException, no traceback
        assert "Traceback" not in result.output
        assert "Timed out" in result.output
        assert str(held_sessions_lock) in result.output
        assert f"lsof {held_sessions_lock}" in result.output
        assert "cw dev-queue serve" in result.output
        assert SESSIONS_LOCK_TIMEOUT_ENV in result.output
        # One message, not the same text twice (log-and-raise duplication).
        assert result.output.count("Timed out") == 1


_LOCK_WAIT_SID = "wait-sess-1"
_LOCK_WAIT_COMMANDS: dict[str, list[str]] = {
    "spawn-close": ["spawn", "close", _LOCK_WAIT_SID],
}


def _seed_lock_wait_world(tmp_path: Path, fake: FakeNativeDaemonClient) -> None:
    """A RUNNING ``WAIT-1`` row bound to a live DAEMON session."""
    from cw.dev_queue import save_dev_queue
    from cw.models import DevQueueStore, QueueItemStatus
    from tests._shared.session_seeding import _make_ticket_task

    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    save_state(
        CwState(
            sessions=[
                _make_daemon_session(
                    id=_LOCK_WAIT_SID,
                    name="test-client/auto-dev/WAIT-1",
                    client="test-client",
                    workspace_path=workspace,
                    surface_ref=fake.seed_live_worker(workspace),
                    worktree_path=None,
                    started_at=datetime.now(UTC),
                )
            ]
        )
    )
    save_dev_queue(
        DevQueueStore(
            tasks=[
                _make_ticket_task(
                    ticket_id="WAIT-1",
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    session_id=_LOCK_WAIT_SID,
                )
            ]
        )
    )


class TestOperatorCommandLockWait:
    """`cw spawn close` waits 5 s, not 60 s, on a held lock (#2694)."""

    @pytest.fixture(autouse=True)
    def _fake_daemon(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        from cw import _flock
        from tests._shared.lock_helpers import _FakeClock

        for target in (
            "cw.cli.spawn.get_native_daemon_client",
            "cw.cli.dev_queue.crud.get_native_daemon_client",
            "cw.reconcile._deps.get_native_daemon_client",
        ):
            monkeypatch.setattr(target, lambda: mock_native_daemon)
        _seed_lock_wait_world(tmp_path, mock_native_daemon)
        self.clock = _FakeClock()
        monkeypatch.setattr(_flock, "time", self.clock)

    @pytest.mark.parametrize(
        ("raw", "close_wait"),
        [(None, 5.0), ("abc", 5.0), ("300", 5.0)],
        ids=["unset", "invalid", "explicit-300"],
    )
    @pytest.mark.parametrize("command", list(_LOCK_WAIT_COMMANDS))
    def test_wait_then_fail_non_zero(
        self,
        held_sessions_lock: Path,
        monkeypatch: pytest.MonkeyPatch,
        command: str,
        raw: str | None,
        close_wait: float,
    ) -> None:
        if raw is None:
            monkeypatch.delenv(SESSIONS_LOCK_TIMEOUT_ENV, raising=False)
        else:
            monkeypatch.setenv(SESSIONS_LOCK_TIMEOUT_ENV, raw)

        result = CliRunner().invoke(main, _LOCK_WAIT_COMMANDS[command])

        assert result.exit_code == 1, result.output
        assert self.clock.now == pytest.approx(close_wait)

    @pytest.mark.parametrize("command", list(_LOCK_WAIT_COMMANDS))
    def test_timeout_names_the_recorded_holder(
        self, monkeypatch: pytest.MonkeyPatch, command: str
    ) -> None:
        from cw.config import sessions_lock_file

        monkeypatch.delenv(SESSIONS_LOCK_TIMEOUT_ENV, raising=False)
        lock = sessions_lock_file()
        lock.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "cmd": "cw dev-queue serve",
                    "acquired_at": datetime.now(UTC).isoformat(),
                }
            )
        )

        with lock.open("a+") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            result = CliRunner().invoke(main, _LOCK_WAIT_COMMANDS[command])

        assert result.exit_code == 1
        assert result.output.count("Timed out") == 1
        assert f"Recorded holder: pid {os.getpid()} (`cw dev-queue serve`)" in (
            result.output
        )
        assert "CLIENT" not in result.output  # no stale-state table


class TestPeek:
    """Tests for `cw peek` — read-only session output snapshot from transcript."""

    def _make_session(
        self,
        tmp_path: Path,
        *,
        status: SessionStatus = SessionStatus.ACTIVE,
        claude_session_id: str | None = "abc12345",
        sess_id: str = "peeksess",
        name: str = "test-client/impl",
    ) -> Session:
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        worktree = tmp_path / "worktree"
        worktree.mkdir(parents=True, exist_ok=True)
        session = _make_daemon_session(
            id=sess_id,
            name=name,
            client="test-client",
            status=status,
            workspace_path=workspace,
            worktree_path=worktree,
            surface_ref=None,
            claude_session_id=claude_session_id,
            started_at=datetime.now(UTC),
        )
        state = load_state()
        state.sessions.append(session)
        save_state(state)
        return session

    @staticmethod
    def _write_transcript(
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        session: Session,
        text: str,
    ) -> None:
        """Place a Claude-shaped transcript for *session* and patch Path.home.

        Delegates the actual record write to the shared
        ``_write_stop_hook_transcript`` (same single-assistant-record shape);
        this wrapper only adds what every caller here needs on top of it --
        deriving the cwd from *session* and patching ``Path.home`` so
        ``claude_project_dir`` resolves under the tmp tree.
        """
        fake_home = tmp_path / "fake-home"
        cwd = session.worktree_path or session.workspace_path
        claude_session_id = session.claude_session_id
        assert claude_session_id is not None
        _write_stop_hook_transcript(fake_home, cwd, claude_session_id, text)
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

    @staticmethod
    def _patch_empty_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Point ``Path.home`` at an empty tmp home (no transcript present)."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "empty-home")

    def test_peek_happy_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = self._make_session(tmp_path)
        self._write_transcript(monkeypatch, tmp_path, session, "hello world")

        runner = CliRunner()
        result = runner.invoke(main, ["peek", session.name])
        assert result.exit_code == 0, result.output
        assert "hello world" in result.output

    def test_peek_by_session_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = self._make_session(tmp_path, sess_id="id99999")
        self._write_transcript(monkeypatch, tmp_path, session, "output via id")

        runner = CliRunner()
        result = runner.invoke(main, ["peek", session.id])
        assert result.exit_code == 0, result.output
        assert "output via id" in result.output

    def test_peek_unknown_session_exits_1(self, tmp_path: Path) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["peek", "no-such-session"])
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_peek_completed_session_exits_1(self, tmp_path: Path) -> None:
        session = self._make_session(tmp_path, status=SessionStatus.COMPLETED)
        runner = CliRunner()
        result = runner.invoke(main, ["peek", session.name])
        assert result.exit_code == 1
        assert "completed" in result.output
        assert f"cw session result {session.id}" in result.output
        assert "post-mortem" not in result.output

    def test_peek_no_claude_session_id_exits_1(self, tmp_path: Path) -> None:
        session = self._make_session(tmp_path, claude_session_id=None)
        runner = CliRunner()
        result = runner.invoke(main, ["peek", session.name])
        assert result.exit_code == 1
        assert "Claude session id" in result.output

    def test_peek_missing_transcript_exits_1_with_suggestion(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Session is ACTIVE with a claude_session_id, but no transcript exists.
        session = self._make_session(tmp_path)
        self._patch_empty_home(monkeypatch, tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["peek", session.name])
        assert result.exit_code == 1
        assert f"cw session show {session.id}" in result.output
        assert "post-mortem" not in result.output

    def test_peek_default_lines_tails_50(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = self._make_session(tmp_path)
        body = "\n".join(f"line{i}" for i in range(60))
        self._write_transcript(monkeypatch, tmp_path, session, body)

        runner = CliRunner()
        result = runner.invoke(main, ["peek", session.name])
        assert result.exit_code == 0, result.output
        emitted = result.output.strip().splitlines()
        assert len(emitted) == 50
        assert emitted[-1] == "line59"
        assert emitted[0] == "line10"

    def test_peek_custom_lines(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = self._make_session(tmp_path)
        body = "\n".join(f"line{i}" for i in range(60))
        self._write_transcript(monkeypatch, tmp_path, session, body)

        runner = CliRunner()
        result = runner.invoke(main, ["peek", "--lines", "10", session.name])
        assert result.exit_code == 0, result.output
        emitted = result.output.strip().splitlines()
        assert len(emitted) == 10
        assert emitted[-1] == "line59"

    def test_peek_scrollback_bounds_window(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # scrollback caps how many trailing transcript lines are considered:
        # with 60 lines but --scrollback 5, only the last 5 are eligible, so
        # --lines 50 yields 5. No "fewer than" warning because the user
        # intentionally capped the window via --scrollback.
        session = self._make_session(tmp_path)
        body = "\n".join(f"line{i}" for i in range(60))
        self._write_transcript(monkeypatch, tmp_path, session, body)

        runner = CliRunner()
        result = runner.invoke(
            main, ["peek", "--scrollback", "5", "--lines", "50", session.name]
        )
        assert result.exit_code == 0, result.output
        emitted = [ln for ln in result.output.splitlines() if ln.startswith("line")]
        assert emitted == ["line55", "line56", "line57", "line58", "line59"]
        assert "fewer than" not in result.stderr

    def test_peek_warns_when_fewer_lines_available(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = self._make_session(tmp_path)
        self._write_transcript(monkeypatch, tmp_path, session, "line1\nline2\nline3")

        runner = CliRunner()
        result = runner.invoke(main, ["peek", "--lines", "50", session.name])
        assert result.exit_code == 0
        assert "fewer than" in result.stderr
        # The available content is still emitted alongside the warning.
        assert "line1" in result.output
        assert "line3" in result.output

    def test_peek_transcript_with_no_assistant_blocks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A transcript holding only non-assistant records → exit 0, no output.

        No assistant text means nothing to surface; peek succeeds quietly
        rather than erroring, and emits no warning (empty content).
        """
        session = self._make_session(tmp_path)
        fake_home = tmp_path / "fake-home"
        cwd = session.worktree_path or session.workspace_path
        encoded = str(cwd).replace("/", "-").replace(".", "-")
        transcript_dir = fake_home / ".claude" / "projects" / encoded
        transcript_dir.mkdir(parents=True, exist_ok=True)
        user_record = {
            "type": "user",
            "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        }
        (transcript_dir / f"{session.claude_session_id}.jsonl").write_text(
            json.dumps(user_record) + "\n"
        )
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

        runner = CliRunner()
        result = runner.invoke(main, ["peek", session.name])
        assert result.exit_code == 0, result.output
        assert result.output.strip() == ""


class TestAmbiguousSessionName:
    """#2237: name-accepting commands refuse an ambiguous name, listing ids."""

    _NAME = "test-client/impl"
    _IDS = ("dupname1", "dupname2")

    def _seed_same_named(
        self, tmp_path: Path, *, status: SessionStatus = SessionStatus.BACKGROUNDED
    ) -> None:
        save_state(
            CwState(
                sessions=[
                    _make_daemon_session(
                        id=sid,
                        name=self._NAME,
                        client="test-client",
                        status=status,
                        workspace_path=tmp_path,
                        worktree_path=None,
                        surface_ref=None,
                        claude_session_id="abc12345",
                    )
                    for sid in self._IDS
                ]
            )
        )

    def _assert_candidates_reported(self, result: Result) -> None:
        assert result.exit_code != 0
        for sid in self._IDS:
            assert sid in result.output
        assert "pass an id to choose" in result.output

    def test_peek_ambiguous_name_reports_candidates(self, tmp_path: Path) -> None:
        self._seed_same_named(tmp_path, status=SessionStatus.ACTIVE)
        result = CliRunner().invoke(main, ["peek", self._NAME])
        self._assert_candidates_reported(result)


# ---------------------------------------------------------------------------
# TestDevQueueRunQuiet
# ---------------------------------------------------------------------------


class TestDevQueueRunQuiet:
    """--quiet flag for cw dev-queue run suppresses operator stdout."""

    def test_quiet_flag_suppresses_output(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With --quiet, run_dispatch_loop is called with emit=None."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        captured_emit: list[object] = []

        def _fake_loop(
            *,
            max_parallel: object = None,
            once: bool = False,
            use_plan: bool = False,
            parent: object = None,
            native_daemon: object = None,
            emit: object = None,
            auto_ff: bool = True,
            client: str | None = None,
            force: bool = False,
        ) -> None:
            captured_emit.append(emit)

        monkeypatch.setattr(cli_module, "run_dispatch_loop", _fake_loop)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "run", "--once", "--quiet"])
        assert result.exit_code == 0, result.output
        assert captured_emit == [None], (
            f"Expected emit=None for --quiet but got: {captured_emit!r}"
        )

    def test_verbose_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without --quiet, run_dispatch_loop is called with a non-None emit."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        captured_emit: list[object] = []

        def _fake_loop(
            *,
            max_parallel: object = None,
            once: bool = False,
            use_plan: bool = False,
            parent: object = None,
            native_daemon: object = None,
            emit: object = None,
            auto_ff: bool = True,
            client: str | None = None,
            force: bool = False,
        ) -> None:
            captured_emit.append(emit)

        monkeypatch.setattr(cli_module, "run_dispatch_loop", _fake_loop)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "run", "--once"])
        assert result.exit_code == 0, result.output
        assert len(captured_emit) == 1
        assert callable(captured_emit[0]), (
            f"Expected callable emit but got: {captured_emit[0]!r}"
        )

    def test_auto_ff_on_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Bare invocation passes auto_ff=True to run_dispatch_loop."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        captured_auto_ff: list[bool] = []

        def _fake_loop(
            *,
            max_parallel: object = None,
            once: bool = False,
            use_plan: bool = False,
            parent: object = None,
            native_daemon: object = None,
            emit: object = None,
            auto_ff: bool = True,
            client: str | None = None,
            force: bool = False,
        ) -> None:
            captured_auto_ff.append(auto_ff)

        monkeypatch.setattr(cli_module, "run_dispatch_loop", _fake_loop)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "run", "--once"])
        assert result.exit_code == 0, result.output
        assert captured_auto_ff == [True], (
            f"Expected auto_ff=True by default but got: {captured_auto_ff!r}"
        )

    def test_no_auto_ff_flag_disables(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """--no-auto-ff passes auto_ff=False to run_dispatch_loop."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        captured_auto_ff: list[bool] = []

        def _fake_loop(
            *,
            max_parallel: object = None,
            once: bool = False,
            use_plan: bool = False,
            parent: object = None,
            native_daemon: object = None,
            emit: object = None,
            auto_ff: bool = True,
            client: str | None = None,
            force: bool = False,
        ) -> None:
            captured_auto_ff.append(auto_ff)

        monkeypatch.setattr(cli_module, "run_dispatch_loop", _fake_loop)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "run", "--once", "--no-auto-ff"])
        assert result.exit_code == 0, result.output
        assert captured_auto_ff == [False], (
            f"Expected auto_ff=False with --no-auto-ff but got: {captured_auto_ff!r}"
        )


# ---------------------------------------------------------------------------
# Tests: dev-queue run --client
# ---------------------------------------------------------------------------


class TestDevQueueRunClientFilter:
    """Tests for --client/-c scoping on cw dev-queue run."""

    def test_client_flag_passed_to_run_dispatch_loop(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--client X passes client='X' to run_dispatch_loop."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        write_clients_yaml(ClientSpec("my-client", str(tmp_path)))

        captured_client: list[str | None] = []

        def _fake_loop(
            *,
            max_parallel: object = None,
            once: bool = False,
            use_plan: bool = False,
            parent: object = None,
            native_daemon: object = None,
            emit: object = None,
            auto_ff: bool = True,
            client: str | None = None,
            force: bool = False,
        ) -> None:
            captured_client.append(client)

        monkeypatch.setattr(cli_module, "run_dispatch_loop", _fake_loop)

        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "run", "--once", "--client", "my-client"]
        )
        assert result.exit_code == 0, result.output
        assert captured_client == ["my-client"], (
            f"Expected client='my-client' but got: {captured_client!r}"
        )

    def test_no_client_flag_passes_none_to_run_dispatch_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Omitting --client passes client=None to run_dispatch_loop."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        captured_client: list[str | None] = []

        def _fake_loop(
            *,
            max_parallel: object = None,
            once: bool = False,
            use_plan: bool = False,
            parent: object = None,
            native_daemon: object = None,
            emit: object = None,
            auto_ff: bool = True,
            client: str | None = None,
            force: bool = False,
        ) -> None:
            captured_client.append(client)

        monkeypatch.setattr(cli_module, "run_dispatch_loop", _fake_loop)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "run", "--once"])
        assert result.exit_code == 0, result.output
        assert captured_client == [None], (
            f"Expected client=None but got: {captured_client!r}"
        )

    def test_unknown_client_exits_nonzero(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """--client unknown-name exits with non-zero and mentions the name."""
        from cw.cli import main

        write_clients_yaml(ClientSpec("real-client", str(tmp_path)))

        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "run", "--once", "--client", "unknown-name"]
        )
        assert result.exit_code != 0
        assert "unknown-name" in result.output


# ---------------------------------------------------------------------------
# TestDevQueueServe
# ---------------------------------------------------------------------------


class TestDevQueueServe:
    """Tests for ``cw dev-queue serve`` CLI command."""

    def _fake_serve(self) -> tuple[list[dict[str, object]], object]:
        """Return a (captured_calls, fake_fn) pair for monkeypatching."""
        captured: list[dict[str, object]] = []

        def _fn(**kwargs: object) -> None:
            captured.append(dict(kwargs))

        return captured, _fn

    def test_serve_invokes_run_dispatch_serve(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Basic invocation calls run_dispatch_serve."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        captured, fake_fn = self._fake_serve()
        monkeypatch.setattr(cli_module, "run_dispatch_serve", fake_fn)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "serve"])
        assert result.exit_code == 0, result.output
        assert len(captured) == 1

    def test_default_flags(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Default flag values: max_parallel=None, use_plan=False, max_restarts=-1."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        captured, fake_fn = self._fake_serve()
        monkeypatch.setattr(cli_module, "run_dispatch_serve", fake_fn)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "serve"])
        assert result.exit_code == 0, result.output
        kw = captured[0]
        assert kw["max_parallel"] is None
        assert kw["use_plan"] is False
        assert kw["auto_ff"] is True
        assert kw["max_restarts"] == -1
        assert kw["client"] is None

    def test_quiet_flag_passes_emit_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """--quiet passes emit=None to run_dispatch_serve."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        captured, fake_fn = self._fake_serve()
        monkeypatch.setattr(cli_module, "run_dispatch_serve", fake_fn)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "serve", "--quiet"])
        assert result.exit_code == 0, result.output
        assert captured[0]["emit"] is None

    def test_verbose_emit_is_callable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without --quiet, emit is a callable."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        captured, fake_fn = self._fake_serve()
        monkeypatch.setattr(cli_module, "run_dispatch_serve", fake_fn)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "serve"])
        assert result.exit_code == 0, result.output
        assert callable(captured[0]["emit"])

    def test_max_restarts_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """--max-restarts N is forwarded to run_dispatch_serve."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        captured, fake_fn = self._fake_serve()
        monkeypatch.setattr(cli_module, "run_dispatch_serve", fake_fn)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "serve", "--max-restarts", "3"])
        assert result.exit_code == 0, result.output
        assert captured[0]["max_restarts"] == 3

    def test_use_plan_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """--use-plan is forwarded to run_dispatch_serve."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        captured, fake_fn = self._fake_serve()
        monkeypatch.setattr(cli_module, "run_dispatch_serve", fake_fn)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "serve", "--use-plan"])
        assert result.exit_code == 0, result.output
        assert captured[0]["use_plan"] is True

    def test_no_auto_ff_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """--no-auto-ff passes auto_ff=False."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        captured, fake_fn = self._fake_serve()
        monkeypatch.setattr(cli_module, "run_dispatch_serve", fake_fn)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "serve", "--no-auto-ff"])
        assert result.exit_code == 0, result.output
        assert captured[0]["auto_ff"] is False

    def test_client_flag_validated(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--client is validated; unknown client produces non-zero exit."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        write_clients_yaml(ClientSpec("my-client", str(tmp_path)))

        captured, fake_fn = self._fake_serve()
        monkeypatch.setattr(cli_module, "run_dispatch_serve", fake_fn)

        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "serve", "--client", "unknown-client"]
        )
        assert result.exit_code != 0
        assert len(captured) == 0

    def test_client_flag_forwarded(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--client MY-CLIENT is forwarded to run_dispatch_serve."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        write_clients_yaml(ClientSpec("my-client", str(tmp_path)))

        captured, fake_fn = self._fake_serve()
        monkeypatch.setattr(cli_module, "run_dispatch_serve", fake_fn)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "serve", "--client", "my-client"])
        assert result.exit_code == 0, result.output
        assert captured[0]["client"] == "my-client"

    def test_parent_flag_forwarded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """--parent is forwarded to run_dispatch_serve."""
        from cw.cli import main
        from cw.cli.dev_queue import run as cli_module

        captured, fake_fn = self._fake_serve()
        monkeypatch.setattr(cli_module, "run_dispatch_serve", fake_fn)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "serve", "--parent", "sess-xyz"])
        assert result.exit_code == 0, result.output
        assert captured[0]["parent"] == "sess-xyz"

    def test_no_once_flag(self) -> None:
        """serve does not accept --once; run is the one-shot command."""
        from cw.cli import main

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "serve", "--once"])
        assert result.exit_code != 0
        assert "no such option" in result.output.lower()

    def _route_supervised(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        """Patch both serve paths; return (supervised calls, in-process calls)."""
        from cw.cli.dev_queue import run as cli_module

        supervised, fake_supervised = self._fake_serve()
        direct, fake_direct = self._fake_serve()
        monkeypatch.setattr(cli_module, "run_supervised_serve", fake_supervised)
        monkeypatch.setattr(cli_module, "run_dispatch_serve", fake_direct)
        return supervised, direct

    def test_serve_supervised_routes_to_supervisor_with_options(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#3726: --supervised hands the raw options (incl. quiet) to the parent."""
        supervised, direct = self._route_supervised(monkeypatch)
        result = CliRunner().invoke(
            main,
            [
                "dev-queue",
                "serve",
                "--supervised",
                "--quiet",
                "-p",
                "3",
                "--use-plan",
                "--parent",
                "sess-1",
                "--no-auto-ff",
                "--max-restarts",
                "2",
            ],
        )
        assert result.exit_code == 0, result.output
        assert direct == []
        assert supervised == [
            {
                "max_parallel": 3,
                "use_plan": True,
                "parent": "sess-1",
                "quiet": True,
                "auto_ff": False,
                "client": None,
                "max_restarts": 2,
            }
        ]

    def test_serve_supervised_force_is_usage_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        supervised, direct = self._route_supervised(monkeypatch)
        result = CliRunner().invoke(
            main, ["dev-queue", "serve", "--supervised", "--force"]
        )
        assert result.exit_code == 2
        assert (
            "--supervised cannot be combined with --force: the supervised loop"
            " must hold the dispatch-loop lock so the code-identity guard can see"
            " it."
        ) in " ".join(result.output.split())
        assert supervised == []
        assert direct == []

    def test_serve_supervised_validates_client(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(ClientSpec("my-client", str(tmp_path)))
        supervised, _direct = self._route_supervised(monkeypatch)
        result = CliRunner().invoke(
            main, ["dev-queue", "serve", "--supervised", "-c", "unknown-client"]
        )
        assert result.exit_code != 0
        assert supervised == []

    def test_serve_supervised_help_text(self) -> None:
        result = CliRunner().invoke(main, ["dev-queue", "serve", "--help"])
        assert result.exit_code == 0, result.output
        assert (
            "Run the dispatch loop as a child of a small supervisor that restarts"
            " it from the currently installed code at an idle point when the"
            " checkout moves, or on SIGHUP (the tick in progress finishes first)."
            " Cannot be combined with --force."
        ) in " ".join(result.output.split())


# ---------------------------------------------------------------------------
# Tests: dev-queue run/serve singleton lock (#1362)
# ---------------------------------------------------------------------------


@contextmanager
def _hold_foreign_dispatch_loop_lock(pid: int, cmd: str) -> Iterator[None]:
    """Seed holder identity JSON and hold the dispatch-loop lock via a raw fd.

    fcntl.flock is per open-file-description, so this denies acquisition even
    from the same process — exactly what a real second ``cw`` process would do.
    """
    from cw.config import dispatch_loop_lock_file

    lock_path = dispatch_loop_lock_file()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(json.dumps({"pid": pid, "cmd": cmd}))
    fd = lock_path.open("r+")
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        fd.close()


class TestDevQueueSingletonLock:
    """A held dispatch-loop lock blocks both run and serve, both directions (#1362)."""

    def test_run_blocked_when_run_already_running(self) -> None:
        """``run --once`` exits non-zero naming the holding run process."""
        from cw.cli import main

        runner = CliRunner()
        with _hold_foreign_dispatch_loop_lock(999999, "cw dev-queue run"):
            result = runner.invoke(main, ["dev-queue", "run", "--once"])
        assert result.exit_code != 0
        assert "999999" in result.output
        assert "cw dev-queue run" in result.output

    @pytest.mark.usefixtures("no_loop_identity_probe")
    def test_serve_blocked_when_run_already_running(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``serve`` fails fast (no backoff sleep) when a run holds the lock."""
        from cw.cli import main

        sleep_mock = MagicMock()
        monkeypatch.setattr("cw.dispatch_serve.time.sleep", sleep_mock)

        runner = CliRunner()
        with _hold_foreign_dispatch_loop_lock(999999, "cw dev-queue run"):
            result = runner.invoke(main, ["dev-queue", "serve"])
        assert result.exit_code != 0
        assert "999999" in result.output
        assert "cw dev-queue run" in result.output
        # Fast-fail: the supervisor never entered its crash-restart backoff.
        sleep_mock.assert_not_called()

    def test_run_blocked_when_serve_already_running(self) -> None:
        """``run --once`` is blocked by a serve holder (reverse direction)."""
        from cw.cli import main

        runner = CliRunner()
        with _hold_foreign_dispatch_loop_lock(888888, "cw dev-queue serve"):
            result = runner.invoke(main, ["dev-queue", "run", "--once"])
        assert result.exit_code != 0
        assert "cw dev-queue serve" in result.output

    def test_serve_blocked_when_serve_already_running(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``serve`` is blocked by another serve holder."""
        from cw.cli import main

        monkeypatch.setattr("cw.dispatch_serve.time.sleep", MagicMock())

        runner = CliRunner()
        with _hold_foreign_dispatch_loop_lock(888888, "cw dev-queue serve"):
            result = runner.invoke(main, ["dev-queue", "serve"])
        assert result.exit_code != 0
        assert "cw dev-queue serve" in result.output

    def test_run_blocked_across_different_clients(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """R2: the lock is GLOBAL, not per-client — a different --client is
        still blocked.

        A held lock reporting itself as scoped to ``client-a`` must still
        block a ``--client client-b`` launch, proving there is no per-client
        keying (a naive/expected alternative design the ticket explicitly
        rejected).
        """
        from cw.cli import main

        write_clients_yaml(
            ClientSpec("client-a", str(tmp_path / "a")),
            ClientSpec("client-b", str(tmp_path / "b")),
        )

        runner = CliRunner()
        with _hold_foreign_dispatch_loop_lock(
            999999, "cw dev-queue run --client client-a"
        ):
            result = runner.invoke(
                main, ["dev-queue", "run", "--once", "--client", "client-b"]
            )
        assert result.exit_code != 0
        assert "cw dev-queue run --client client-a" in result.output

    def test_force_flag_bypasses_lock_on_run(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """``run --once --force`` bypasses a held lock, exits 0, and warns."""
        from cw.cli import main

        runner = CliRunner()
        with (
            _hold_foreign_dispatch_loop_lock(999999, "cw dev-queue run"),
            caplog.at_level(logging.WARNING, logger="cw.dispatch"),
        ):
            result = runner.invoke(main, ["dev-queue", "run", "--once", "--force"])
        assert result.exit_code == 0, result.output
        assert any("force" in record.message.lower() for record in caplog.records)

    def test_force_flag_bypasses_lock_on_serve(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """``serve --force`` bypasses a held lock; force reaches the warning path."""
        from cw.cli import main
        from cw.dispatch import run_dispatch_loop as real_loop

        def _once_loop(
            *,
            max_parallel: int | None = None,
            use_plan: bool = False,
            parent: str | None = None,
            emit: Callable[[str], None] | None = None,
            auto_ff: bool = True,
            client: str | None = None,
            force: bool = False,
        ) -> None:
            # Force a single tick so the supervisor returns cleanly instead of
            # looping forever, while still exercising the real force-bypass path.
            real_loop(
                max_parallel=max_parallel,
                once=True,
                use_plan=use_plan,
                parent=parent,
                emit=emit,
                auto_ff=auto_ff,
                client=client,
                force=force,
            )

        monkeypatch.setattr("cw.dispatch_serve.run_dispatch_loop", _once_loop)

        runner = CliRunner()
        with (
            _hold_foreign_dispatch_loop_lock(999999, "cw dev-queue run"),
            caplog.at_level(logging.WARNING, logger="cw.dispatch"),
        ):
            result = runner.invoke(main, ["dev-queue", "serve", "--force"])
        assert result.exit_code == 0, result.output
        assert any("force" in record.message.lower() for record in caplog.records)


# ---------------------------------------------------------------------------
# Tests: _format_status_human
# ---------------------------------------------------------------------------


class TestFormatStatusHuman:
    def test_format_status_human_shows_last_tick_section(self) -> None:
        """_format_status_human renders last-tick section when data present."""
        from cw.cli.orchestrate import _format_status_human
        from cw.orchestrate import OrchestratorStatus, TickSummary

        tick = TickSummary(
            claimed=2,
            pending=1,
            running=2,
            cap=3,
            skip_reason="none",
            tick_at=datetime(2026, 6, 5, 12, 0, 0, tzinfo=UTC),
        )
        status = OrchestratorStatus(
            generated_at=datetime(2026, 6, 5, 12, 0, 0, tzinfo=UTC),
            last_tick_by_client={"my-client": tick},
        )
        output = _format_status_human(status)
        assert "Last dispatch tick" in output
        assert "my-client" in output
        assert "claimed=2" in output
        assert "skip=none" in output

    def test_format_status_human_no_last_tick_when_empty(self) -> None:
        """_format_status_human shows 'no dispatch ticks' when empty."""
        from cw.cli.orchestrate import _format_status_human
        from cw.orchestrate import OrchestratorStatus

        status = OrchestratorStatus(
            generated_at=datetime(2026, 6, 5, 12, 0, 0, tzinfo=UTC),
        )
        output = _format_status_human(status)
        assert "no dispatch ticks recorded" in output

    def test_format_status_human_last_stage_placeholder(
        self, tmp_config_dir: Path
    ) -> None:
        """Sessions with no stage events show placeholder text."""
        from cw.cli.orchestrate import _format_status_human
        from cw.orchestrate import OrchestratorStatus, SessionSummary

        sess = SessionSummary(
            id="s1",
            name="test/impl/s1",
            client="test",
            status="active",
            purpose="impl",
            started_at=datetime(2026, 6, 5, 12, 0, 0, tzinfo=UTC),
            last_stage=None,
        )
        status = OrchestratorStatus(
            generated_at=datetime(2026, 6, 5, 12, 0, 0, tzinfo=UTC),
            running_sessions=[sess],
        )
        output = _format_status_human(status)
        assert "last_stage=(none — no stage events recorded for this session)" in output

    def test_format_status_human_monitored_pr_shows_role(
        self, tmp_config_dir: Path
    ) -> None:
        """MonitoredPR line in _format_status_human includes role field."""
        from cw.cli.orchestrate import _format_status_human
        from cw.orchestrate import MonitoredPR, OrchestratorStatus

        pr = MonitoredPR(
            repo="owner/repo",
            pr_number=42,
            role="author",
            status="watching",
            unresolved_threads=0,
        )
        status = OrchestratorStatus(
            generated_at=datetime(2026, 6, 5, 12, 0, 0, tzinfo=UTC),
            monitored_prs=[pr],
        )
        output = _format_status_human(status)
        assert "role=author" in output

    def test_format_status_human_pr_renders_ci_and_mergeable_populated(
        self, tmp_config_dir: Path
    ) -> None:
        """_format_status_human includes ci_status and mergeable when populated."""
        from cw.cli.orchestrate import _format_status_human
        from cw.orchestrate import MonitoredPR, OrchestratorStatus

        pr = MonitoredPR(
            repo="owner/repo",
            pr_number=7,
            role="author",
            status="watching",
            unresolved_threads=0,
            ci_status="success",
            mergeable=True,
        )
        status = OrchestratorStatus(
            generated_at=datetime(2026, 6, 5, 12, 0, 0, tzinfo=UTC),
            monitored_prs=[pr],
        )
        output = _format_status_human(status)
        assert "ci=success" in output
        assert "mergeable=True" in output

    def test_format_status_human_pr_ci_none_renders_as_placeholder(
        self, tmp_config_dir: Path
    ) -> None:
        """_format_status_human renders (none) for None ci_status and mergeable."""
        from cw.cli.orchestrate import _format_status_human
        from cw.orchestrate import MonitoredPR, OrchestratorStatus

        pr = MonitoredPR(
            repo="owner/repo",
            pr_number=8,
            role="author",
            status="watching",
            unresolved_threads=0,
            # ci_status and mergeable default to None
        )
        status = OrchestratorStatus(
            generated_at=datetime(2026, 6, 5, 12, 0, 0, tzinfo=UTC),
            monitored_prs=[pr],
        )
        output = _format_status_human(status)
        assert "ci=(none)" in output
        assert "mergeable=(none)" in output

    def test_format_status_human_multi_lane_shows_indented_lines(self) -> None:
        """Multi-lane tick renders indented lane lines after the client summary."""
        from cw.cli.orchestrate import _format_status_human
        from cw.orchestrate import OrchestratorStatus, TickSummary

        tick = TickSummary(
            claimed=1,
            pending=2,
            running=1,
            cap=3,
            skip_reason="none",
            tick_at=datetime(2026, 6, 12, 0, 0, 0, tzinfo=UTC),
            lanes={
                "fast": {"claimed": 1, "running": 1, "pending": 0},
                "slow": {"claimed": 0, "running": 0, "pending": 2},
            },
        )
        status = OrchestratorStatus(
            generated_at=datetime(2026, 6, 12, 0, 0, 0, tzinfo=UTC),
            last_tick_by_client={"lane-client": tick},
        )
        output = _format_status_human(status)
        assert "    fast: claimed=1 running=1 blocked=0 pending=0" in output
        assert "    slow: claimed=0 running=0 blocked=0 pending=2" in output

    def test_format_status_human_single_default_lane_no_indented_lines(self) -> None:
        """Single 'default' lane tick does not render indented lane lines."""
        from cw.cli.orchestrate import _format_status_human
        from cw.orchestrate import OrchestratorStatus, TickSummary

        tick = TickSummary(
            claimed=1,
            pending=0,
            running=1,
            cap=2,
            skip_reason="none",
            tick_at=datetime(2026, 6, 12, 0, 0, 0, tzinfo=UTC),
            lanes={"default": {"claimed": 1, "running": 1, "pending": 0}},
        )
        status = OrchestratorStatus(
            generated_at=datetime(2026, 6, 12, 0, 0, 0, tzinfo=UTC),
            last_tick_by_client={"single-client": tick},
        )
        output = _format_status_human(status)
        # No indented lane breakdown when the only lane is DEFAULT_LANE
        assert "    default:" not in output
        assert "    fast:" not in output

    def test_format_status_human_empty_lanes_no_indented_lines(self) -> None:
        """Empty lanes dict renders no indented lane lines (legacy events)."""
        from cw.cli.orchestrate import _format_status_human
        from cw.orchestrate import OrchestratorStatus, TickSummary

        tick = TickSummary(
            claimed=0,
            pending=1,
            running=0,
            cap=2,
            skip_reason="none",
            tick_at=datetime(2026, 6, 12, 0, 0, 0, tzinfo=UTC),
            lanes={},
        )
        status = OrchestratorStatus(
            generated_at=datetime(2026, 6, 12, 0, 0, 0, tzinfo=UTC),
            last_tick_by_client={"empty-lanes-client": tick},
        )
        output = _format_status_human(status)
        # No lane breakdown lines at all
        assert "    " not in output.split("Last dispatch tick")[1].split("\n\n")[0]


class TestDevQueueStatusWithTick:
    def test_dev_queue_status_shows_last_tick(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """dev-queue status renders last-tick section when tick data present."""
        from cw.dev_queue import add_ticket
        from cw.events import record_event
        from cw.models import OrchestratorEventType, QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-999",
                client="tick-client",
                priority=5,
                status=QueueItemStatus.PENDING,
            )
        )
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "tick-client",
                "claimed": 1,
                "pending": 0,
                "running": 1,
                "cap": 2,
                "skip_reason": "cap_full",
            },
        )

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "Last dispatch tick per client:" in result.output
        assert "tick-client" in result.output
        assert "claimed=1" in result.output
        assert "skip=cap_full" in result.output

    def test_dev_queue_status_multi_lane_shows_indented_lines(
        self, tmp_config_dir: Path
    ) -> None:
        """Multi-lane tasks produce indented lane breakdown after client summary."""
        from cw.dev_queue import add_ticket
        from cw.events import record_event
        from cw.models import OrchestratorEventType, QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-1",
                client="multi-client",
                priority=5,
                status=QueueItemStatus.PENDING,
                lane="fast",
            )
        )
        add_ticket(
            TicketTask(
                ticket_id="GEN-2",
                client="multi-client",
                priority=3,
                status=QueueItemStatus.PENDING,
                lane="slow",
            )
        )
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "multi-client",
                "claimed": 0,
                "pending": 2,
                "running": 0,
                "cap": 2,
                "skip_reason": "none",
                "lanes": {
                    "fast": {"claimed": 0, "running": 0, "pending": 1},
                    "slow": {"claimed": 0, "running": 0, "pending": 1},
                },
            },
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "    lane fast:" in result.output
        assert "    lane slow:" in result.output

    def test_dev_queue_status_shows_paused_marker(self, tmp_config_dir: Path) -> None:
        """A paused lane override appends the [PAUSED] marker to its line."""
        from cw.config import _save_concurrency_overrides
        from cw.dev_queue import add_ticket
        from cw.events import record_event
        from cw.models import (
            ConcurrencyOverrides,
            LaneConcurrencyOverride,
            OrchestratorEventType,
            QueueItemStatus,
            TicketTask,
        )

        add_ticket(
            TicketTask(
                ticket_id="GEN-P1",
                client="multi-client",
                priority=5,
                status=QueueItemStatus.PENDING,
                lane="fast",
            )
        )
        add_ticket(
            TicketTask(
                ticket_id="GEN-P2",
                client="multi-client",
                priority=3,
                status=QueueItemStatus.PENDING,
                lane="slow",
            )
        )
        _save_concurrency_overrides(
            ConcurrencyOverrides(
                lanes={"multi-client/slow": LaneConcurrencyOverride(paused=True)}
            )
        )
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "multi-client",
                "claimed": 0,
                "pending": 2,
                "running": 0,
                "cap": 2,
                "skip_reason": "none",
                "lanes": {
                    "fast": {"claimed": 0, "running": 0, "pending": 1},
                    "slow": {"claimed": 0, "running": 0, "pending": 1},
                },
            },
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert (
            "    lane slow: pending=1 running=0 blocked=0 signoff=0 [PAUSED]"
            in result.output
        )
        assert (
            "    lane fast: pending=1 running=0 blocked=0 signoff=0\n" in result.output
        )

    def test_dev_queue_status_single_default_lane_no_indented_lines(
        self, tmp_config_dir: Path
    ) -> None:
        """Single default-lane tick renders no indented lane lines."""
        from cw.dev_queue import add_ticket
        from cw.events import record_event
        from cw.models import OrchestratorEventType, QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-3",
                client="default-client",
                priority=5,
                status=QueueItemStatus.PENDING,
            )
        )
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "default-client",
                "claimed": 0,
                "pending": 1,
                "running": 0,
                "cap": 2,
                "skip_reason": "none",
                "lanes": {"default": {"claimed": 0, "running": 0, "pending": 1}},
            },
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        # No indented lane breakdown for single default lane
        assert "    lane default:" not in result.output
        assert "    lane fast:" not in result.output

    def test_dev_queue_status_single_default_lane_paused_with_pending_shows_marker(
        self, tmp_config_dir: Path
    ) -> None:
        """A paused single-default-lane with pending work must not stay silent (#1630).

        Reproduces the ticket's literal bug: previously a paused lane's line
        was suppressed by the single-default-lane noteworthy gate whenever it
        had no RUNNING/BLOCKED/SIGNOFF occupants, even with PENDING tickets
        stranded behind the pause.
        """
        from cw.config import _save_concurrency_overrides
        from cw.dev_queue import add_ticket
        from cw.events import record_event
        from cw.models import (
            ConcurrencyOverrides,
            LaneConcurrencyOverride,
            OrchestratorEventType,
            QueueItemStatus,
            TicketTask,
        )

        add_ticket(
            TicketTask(
                ticket_id="GEN-1630F",
                client="default-client",
                priority=5,
                status=QueueItemStatus.PENDING,
            )
        )
        _save_concurrency_overrides(
            ConcurrencyOverrides(
                lanes={"default-client/default": LaneConcurrencyOverride(paused=True)}
            )
        )
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "default-client",
                "claimed": 0,
                "pending": 1,
                "running": 0,
                "cap": 2,
                "skip_reason": "lane_circuit_paused",
                "lanes": {"default": {"claimed": 0, "running": 0, "pending": 1}},
            },
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "[PAUSED]" in result.output

    def test_dev_queue_status_paused_lane_no_pending_still_shows_paused_lane(
        self, tmp_config_dir: Path
    ) -> None:
        """A paused lane with no pending work is still shown (#2696).

        Inverted from the #1630 "stays quiet" guard: a paused lane is now
        noteworthy on its own, so its lane line prints, and the "Paused
        lanes:" block names the cause (here a legacy pause with no metadata).
        """
        from cw.config import _save_concurrency_overrides
        from cw.dev_queue import add_ticket
        from cw.events import record_event
        from cw.models import (
            ConcurrencyOverrides,
            LaneConcurrencyOverride,
            OrchestratorEventType,
            QueueItemStatus,
            TicketTask,
        )

        add_ticket(
            TicketTask(
                ticket_id="GEN-1630G",
                client="default-client",
                priority=5,
                status=QueueItemStatus.COMPLETED,
            )
        )
        _save_concurrency_overrides(
            ConcurrencyOverrides(
                lanes={"default-client/default": LaneConcurrencyOverride(paused=True)}
            )
        )
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "default-client",
                "claimed": 0,
                "pending": 0,
                "running": 0,
                "cap": 2,
                "skip_reason": "none",
                "lanes": {"default": {"claimed": 0, "running": 0, "pending": 0}},
            },
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "[PAUSED]" in result.output
        assert (
            "    lane default: pending=0 running=0 blocked=0 signoff=0 [PAUSED]"
            in result.output
        )
        assert "Paused lanes:" in result.output
        assert "default-client/default: paused: legacy, since unknown" in result.output

    def test_dev_queue_status_blocked_on_user_shows_in_lane(
        self, tmp_config_dir: Path
    ) -> None:
        """BLOCKED_ON_USER task in non-default lane shows blocked=1 in lane line."""
        from cw.dev_queue import add_ticket
        from cw.events import record_event
        from cw.models import OrchestratorEventType, QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-4",
                client="blocked-client",
                priority=5,
                status=QueueItemStatus.BLOCKED_ON_USER,
                lane="fast",
            )
        )
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "blocked-client",
                "claimed": 0,
                "pending": 0,
                "running": 0,
                "cap": 2,
                "skip_reason": "none",
                "lanes": {"fast": {"claimed": 0, "running": 0, "pending": 0}},
            },
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "    lane fast:" in result.output
        assert "blocked=1" in result.output
        # The row names no session, so its worker is settled and it frees its
        # slot: status counts it as parked (GitHub #3774).
        assert "parked=1" in result.output

    def test_dev_queue_status_blocked_column_in_main_table(
        self, tmp_config_dir: Path
    ) -> None:
        """BLOCKED_ON_USER task appears in main table BLOCKED column. See #633."""
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-633",
                client="approval-client",
                priority=5,
                status=QueueItemStatus.BLOCKED_ON_USER,
            )
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "BLOCKED" in result.output
        assert "approval-client" in result.output
        # BLOCKED column (7-wide, right-aligned) must show 1; all others must be 0.
        for line in result.output.splitlines():
            if "approval-client" in line:
                parts = line.split()
                # parts: [client, pending, running, blocked, completed, cancelled, ...]
                assert parts[3] == "1", f"BLOCKED count wrong: {line!r}"
                assert parts[1] == "0", f"PENDING should be 0: {line!r}"
                assert parts[4] == "0", f"COMPLETED should be 0: {line!r}"
                break

    def test_dev_queue_status_completed_hidden_by_default(
        self, tmp_config_dir: Path
    ) -> None:
        """Completed tickets are omitted from TICKETS column by default. See #308."""
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-200",
                client="filter-client",
                status=QueueItemStatus.RUNNING,
            )
        )
        add_ticket(
            TicketTask(
                ticket_id="GEN-201",
                client="filter-client",
                status=QueueItemStatus.COMPLETED,
            )
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "filter-client" in result.output
        assert "GEN-200" in result.output
        assert "GEN-201" not in result.output

    def test_dev_queue_status_all_shows_completed(self, tmp_config_dir: Path) -> None:
        """--all restores legacy full-ticket display including completed. See #308."""
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-202",
                client="filter-client",
                status=QueueItemStatus.RUNNING,
            )
        )
        add_ticket(
            TicketTask(
                ticket_id="GEN-203",
                client="filter-client",
                status=QueueItemStatus.COMPLETED,
            )
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status", "--all"])
        assert result.exit_code == 0, result.output
        assert "GEN-202" in result.output
        assert "GEN-203" in result.output

    def test_dev_queue_status_blocked_on_user_shown_by_default(
        self, tmp_config_dir: Path
    ) -> None:
        """BLOCKED_ON_USER tickets appear in the default TICKETS column. See #308."""
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-210",
                client="filter-client",
                status=QueueItemStatus.BLOCKED_ON_USER,
            )
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "GEN-210" in result.output

    def test_dev_queue_status_em_dash_when_all_tickets_terminal(
        self, tmp_config_dir: Path
    ) -> None:
        """Active-only filter renders em dash when no active tickets exist. See #308."""
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-220",
                client="filter-client",
                status=QueueItemStatus.CANCELLED,
            )
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "GEN-220" not in result.output
        assert "—" in result.output

    def test_dev_queue_status_failed_ticket_shown_by_default(
        self, tmp_config_dir: Path
    ) -> None:
        """FAILED rows show in default TICKETS; FAILED after CANCELLED (#2406)."""
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-230",
                client="filter-client",
                status=QueueItemStatus.FAILED,
                disposition="abandoned",
            )
        )
        add_ticket(
            TicketTask(
                ticket_id="GEN-231",
                client="filter-client",
                status=QueueItemStatus.COMPLETED,
            )
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        lines = result.output.splitlines()
        header = re.split(r" {2,}", next(x for x in lines if "CLIENT" in x).strip())
        row = re.split(r" {2,}", next(x for x in lines if "filter-client" in x).strip())
        assert row[-1] == "GEN-230"
        assert "GEN-231" not in result.output
        assert header.index("FAILED") == header.index("CANCELLED") + 1
        assert header.index("NEEDS_ATTN") == header.index("FAILED") + 1

    def test_dev_queue_status_failed_column_counts_failed_rows(
        self, tmp_config_dir: Path
    ) -> None:
        """FAILED column counts FAILED rows; RUNNING count unchanged. See #2406."""
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        for ticket_id, status in (
            ("GEN-232", QueueItemStatus.FAILED),
            ("GEN-233", QueueItemStatus.FAILED),
            ("GEN-234", QueueItemStatus.RUNNING),
            ("GEN-235", QueueItemStatus.CANCELLED),
        ):
            add_ticket(
                TicketTask(ticket_id=ticket_id, client="filter-client", status=status)
            )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        lines = result.output.splitlines()
        header = re.split(r" {2,}", next(x for x in lines if "CLIENT" in x).strip())
        row = re.split(r" {2,}", next(x for x in lines if "filter-client" in x).strip())
        assert row[header.index("FAILED")] == "2"
        assert row[header.index("RUNNING")] == "1"

    def test_dev_queue_status_failed_only_client_does_not_render_em_dash(
        self, tmp_config_dir: Path
    ) -> None:
        """A FAILED-only client lists its ticket, not an em dash. See #2406."""
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-240",
                client="failed-only-client",
                status=QueueItemStatus.FAILED,
                disposition="abandoned",
            )
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        line = next(x for x in result.output.splitlines() if "failed-only" in x)
        row = re.split(r" {2,}", line.strip())
        assert row[-1] == "GEN-240"

    def test_dev_queue_status_all_lists_failed_completed_and_cancelled(
        self, tmp_config_dir: Path
    ) -> None:
        """--all still lists FAILED, COMPLETED and CANCELLED rows. See #2406."""
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        for ticket_id, status in (
            ("GEN-250", QueueItemStatus.FAILED),
            ("GEN-251", QueueItemStatus.COMPLETED),
            ("GEN-252", QueueItemStatus.CANCELLED),
        ):
            add_ticket(
                TicketTask(ticket_id=ticket_id, client="filter-client", status=status)
            )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status", "--all"])
        assert result.exit_code == 0, result.output
        assert "GEN-250" in result.output
        assert "GEN-251" in result.output
        assert "GEN-252" in result.output

    def test_status_shows_needs_attn_aggregate(self, tmp_config_dir: Path) -> None:
        """dev-queue status prints a per-client NEEDS_ATTN count (#929)."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, PrState, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-300",
                        client="attn-client",
                        status=QueueItemStatus.RUNNING,
                        pr_state=PrState(attention_state="ci_failing"),
                    ),
                    TicketTask(
                        ticket_id="GEN-301",
                        client="attn-client",
                        status=QueueItemStatus.RUNNING,
                        pr_state=PrState(attention_state=None),
                    ),
                ]
            )
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "NEEDS_ATTN" in result.output
        row = next(line for line in result.output.splitlines() if "attn-client" in line)
        # Fields are separated by 2+ spaces; NEEDS_ATTN is the second-to-last
        # column, immediately before the ticket-id list.
        fields = re.split(r" {2,}", row.strip())
        assert fields[-2] == "1"

    def test_status_needs_attn_ignores_unhydrated_pr_task(
        self, tmp_config_dir: Path
    ) -> None:
        """NEEDS_ATTN counts hydrated attention only; the statusline's ``?N``
        marker for un-hydrated PRs (#1672) does not leak into it."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, PrState, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-310",
                        client="attn-client",
                        status=QueueItemStatus.RUNNING,
                        pr_state=PrState(attention_state="ci_failing"),
                    ),
                    TicketTask(
                        ticket_id="GEN-311",
                        client="attn-client",
                        status=QueueItemStatus.RUNNING,
                        pr_state=PrState(attention_state=None),
                    ),
                    TicketTask(
                        ticket_id="GEN-312",
                        client="attn-client",
                        status=QueueItemStatus.COMPLETED,
                        pr_url="https://github.com/acme/widgets/pull/7",
                        pr_state=None,
                    ),
                ]
            )
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        row = next(line for line in result.output.splitlines() if "attn-client" in line)
        fields = re.split(r" {2,}", row.strip())
        assert fields[-2] == "1"

    def test_status_json_includes_needs_attn(self, tmp_config_dir: Path) -> None:
        """dev-queue status --json exposes needs_attn per client (#929)."""
        import json as _json

        from cw.dev_queue import save_dev_queue
        from cw.events import record_event
        from cw.models import (
            DevQueueStore,
            OrchestratorEventType,
            PrState,
            QueueItemStatus,
            TicketTask,
        )

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-310",
                        client="attn-client",
                        status=QueueItemStatus.RUNNING,
                        pr_state=PrState(attention_state="merge_blocked"),
                    ),
                ]
            )
        )
        record_event(
            OrchestratorEventType.DISPATCH_TICK,
            {
                "client": "attn-client",
                "claimed": 0,
                "pending": 0,
                "running": 1,
                "cap": 2,
                "skip_reason": "none",
            },
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status", "--json"])
        assert result.exit_code == 0, result.output
        data = _json.loads(result.output)
        assert data["attn-client"]["needs_attn"] == 1


def _patch_tick(
    monkeypatch: pytest.MonkeyPatch,
    client_name: str,
    *,
    age_seconds: int = 0,
    running: int = 0,
    cap: int = 3,
    skip_reason: str = "none",
) -> None:
    """Shared ``client_tick_snapshots`` patch for dev-queue status tests.

    Consolidates the two per-class builders ``TestDevQueueStatusBlockedAnnotation``
    and ``TestDevQueueStatusRunningRowDivergence`` used to maintain independently
    (#2142 codex round-4). Defaults preserve each existing call's prior behavior:
    ``age_seconds=0`` gives a fresh ``tick_at`` (the divergence tests' prior
    default), ``cap=3`` matches the blocked-annotation tests' prior hardcoded
    value, and the divergence tests pass ``cap=2`` explicitly. A one-client
    caller of the shared ``tests.conftest._patch_ticks`` (#2696).
    """
    _patch_ticks(
        monkeypatch,
        {
            client_name: {
                "pending": 1,
                "running": running,
                "cap": cap,
                "skip_reason": skip_reason,
                "tick_at": datetime.now(UTC) - timedelta(seconds=age_seconds),
            }
        },
    )


class TestDevQueueStatusBlockedAnnotation:
    """`[BLOCKED — <executor> review, ...]` replaces `[STALE]` when live (#1742).

    A stale tick alone cannot distinguish a dead dispatch loop from one whose
    executor is legitimately mid-review. The executor-blocked marker sidecar
    resolves that ambiguity at the one render site.
    """

    @staticmethod
    def _save_marker(
        client_name: str, ticket_id: str, *, started_seconds_ago: int
    ) -> None:
        from datetime import timedelta

        from cw.dispatch_state import (
            ExecutorBlockedMarker,
            save_executor_blocked_marker,
        )

        save_executor_blocked_marker(
            ExecutorBlockedMarker(
                client=client_name,
                ticket_id=ticket_id,
                executor="codex",
                reviewer_role=None,
                started_at=datetime.now(UTC) - timedelta(seconds=started_seconds_ago),
                session_id=f"sid-{ticket_id}",
            )
        )

    def test_blocked_annotation_replaces_stale_when_marker_present(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-800",
                client="blocked-client",
                status=QueueItemStatus.PENDING,
            )
        )
        _patch_tick(monkeypatch, "blocked-client", age_seconds=850)
        self._save_marker("blocked-client", "1723", started_seconds_ago=449)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "[BLOCKED — codex review, ticket 1723," in result.output
        assert "[STALE" not in result.output
        # Elapsed comes from the marker's own started_at, not the tick age.
        assert "449s]" in result.output
        assert "(+" not in result.output

    def test_stale_still_renders_when_no_marker_present(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression guard: the common case is unchanged."""
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-801",
                client="stale-client",
                status=QueueItemStatus.PENDING,
            )
        )
        _patch_tick(monkeypatch, "stale-client", age_seconds=850)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "[STALE — no tick in " in result.output
        assert "[BLOCKED" not in result.output

    def test_stale_still_renders_when_marker_is_for_another_client(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Marker lookup is client-scoped, not fleet-global."""
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-802",
                client="client-a",
                status=QueueItemStatus.PENDING,
            )
        )
        _patch_tick(monkeypatch, "client-a", age_seconds=850)
        self._save_marker("client-b", "1723", started_seconds_ago=100)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "[STALE — no tick in " in result.output
        assert "[BLOCKED" not in result.output

    def test_blocked_annotation_shows_plus_n_more_for_multiple_markers(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Oldest marker wins the line; the rest collapse to a count suffix."""
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-803",
                client="busy-client",
                status=QueueItemStatus.PENDING,
            )
        )
        _patch_tick(monkeypatch, "busy-client", age_seconds=850)
        self._save_marker("busy-client", "1723", started_seconds_ago=449)
        self._save_marker("busy-client", "1724", started_seconds_ago=100)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "[BLOCKED — codex review, ticket 1723, 449s (+1 more)]" in result.output
        assert "1724" not in result.output

    def test_fresh_tick_with_marker_shows_neither_annotation(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fresh tick already proves the loop alive — the marker is moot."""
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="GEN-804",
                client="fresh-client",
                status=QueueItemStatus.PENDING,
            )
        )
        _patch_tick(monkeypatch, "fresh-client", age_seconds=10)
        self._save_marker("fresh-client", "1723", started_seconds_ago=5)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "[STALE" not in result.output
        assert "[BLOCKED" not in result.output


class TestDevQueueStatusRunningRowDivergence:
    """`[ORPHAN?]` when the tick's session count exceeds the RUNNING row count.

    Admission math deliberately counts DAEMON sessions rather than task rows
    (``dispatch/lanes.py``: a pre-existing session is real host load whether or
    not the queue tracks it), so ``running=2/2 cap_full`` alongside a single
    RUNNING row is not a contradiction the gating should resolve — but it is
    exactly the shape an orphaned fix-agent session produces (#2142), and an
    operator reading the two numbers has no way to tell. Reporting-only: this
    annotates the divergence, it does not change what gets admitted.
    """

    def test_status_flags_running_session_count_exceeding_running_rows(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="2142",
                client="orphan-client",
                status=QueueItemStatus.RUNNING,
            )
        )
        _patch_tick(
            monkeypatch, "orphan-client", running=2, cap=2, skip_reason="cap_full"
        )

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "[ORPHAN?" in result.output
        assert "cw doctor" in result.output

    def test_status_no_divergence_annotation_when_counts_match(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="2143",
                client="matched-client",
                status=QueueItemStatus.RUNNING,
            )
        )
        _patch_tick(monkeypatch, "matched-client", running=1, cap=2)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "[ORPHAN?" not in result.output

    def test_status_no_divergence_annotation_when_running_matches_with_blocked(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A BLOCKED_ON_USER row alongside a matched tick.running/task_running
        count must not spuriously trigger the annotation — this does not
        exercise real lane accounting (see TestDevQueueStatusRunningRowDivergence's
        other tests for that), just the annotation's own comparison."""
        from cw.dev_queue import add_ticket
        from cw.models import QueueItemStatus, TicketTask

        add_ticket(
            TicketTask(
                ticket_id="2144",
                client="blocked-only-client",
                status=QueueItemStatus.BLOCKED_ON_USER,
            )
        )
        _patch_tick(monkeypatch, "blocked-only-client", running=0, cap=2)

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "[ORPHAN?" not in result.output

    # -- #2524: name the sessions no occupied row owns -------------------------

    _ORPHAN_CLIENT = "orphan-client"

    def _seed_orphan_world(
        self,
        monkeypatch: pytest.MonkeyPatch,
        sessions: list[Session],
        *,
        tasks: list[TicketTask] | None = None,
        running: int = 2,
    ) -> None:
        from cw.config import save_state
        from cw.dev_queue import add_ticket
        from cw.models import CwState, QueueItemStatus, TicketTask

        for task in tasks or [
            TicketTask(
                ticket_id="2142",
                client=self._ORPHAN_CLIENT,
                status=QueueItemStatus.RUNNING,
                session_id="owner001",
            )
        ]:
            add_ticket(task)
        save_state(CwState(sessions=sessions))
        _patch_tick(
            monkeypatch,
            self._ORPHAN_CLIENT,
            running=running,
            cap=2,
            skip_reason="cap_full",
        )

    def _orphan_session(
        self,
        sid: str,
        *,
        ticket: str = "2524",
        client: str = "orphan-client",
        minutes_ago: int = 60,
        is_orchestrator: bool = False,
    ) -> Session:
        return _make_daemon_session(
            id=sid,
            name=f"{client}/auto-dev/{ticket}",
            client=client,
            is_orchestrator=is_orchestrator,
            started_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
        )

    def _status_line(self) -> str:
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        # The tick line, not the #2696 "effective:" line that also names the
        # client and now prints before the tick section.
        return next(
            line
            for line in result.output.splitlines()
            if "orphan-client: claimed=" in line
        )

    def test_status_orphan_annotation_names_session_ids_without_occupied_row(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._seed_orphan_world(
            monkeypatch,
            [
                self._orphan_session("owner001", ticket="2142"),
                self._orphan_session("s2524"),
            ],
        )

        line = self._status_line()

        assert "[ORPHAN? — 2 session(s) counted against the ceiling" in line
        assert "no occupied row owns: s2524 (2524)" in line
        assert "owner001" not in line
        assert line.endswith("run cw doctor]")

    def test_status_orphan_annotation_excludes_session_owning_running_row(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._seed_orphan_world(
            monkeypatch,
            [
                self._orphan_session("owner001", ticket="2142"),
                self._orphan_session("s2524"),
            ],
        )

        line = self._status_line()

        assert "s2524" in line
        assert "owner001" not in line

    def test_status_orphan_annotation_excludes_session_pinned_by_blocked_row(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.models import QueueItemStatus, TicketTask

        self._seed_orphan_world(
            monkeypatch,
            [
                self._orphan_session("parked01", ticket="2143"),
                self._orphan_session("s2524"),
            ],
            tasks=[
                TicketTask(
                    ticket_id="2143",
                    client=self._ORPHAN_CLIENT,
                    status=QueueItemStatus.BLOCKED_ON_USER,
                    session_id="parked01",
                )
            ],
        )

        line = self._status_line()

        assert "no occupied row owns: s2524 (2524)" in line
        assert "parked01" not in line

    def test_status_no_orphan_annotation_when_registered_orchestrator_is_extra_session(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#3789: a registered orchestrator uses no ceiling slot, so the tick
        counts only the owner's session (running=1) against the one RUNNING row
        and the divergence annotation stays off."""
        self._seed_orphan_world(
            monkeypatch,
            [
                self._orphan_session("owner001", ticket="2142"),
                self._orphan_session("orch0001", ticket="3789", is_orchestrator=True),
            ],
            running=1,
        )

        line = self._status_line()

        assert "[ORPHAN?" not in line

    def test_status_orphan_annotation_names_leak_not_registered_orchestrator(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#3789: the annotation names the unregistered leaked worker and never
        the registered orchestrator, which is exempt from the ceiling count."""
        self._seed_orphan_world(
            monkeypatch,
            [
                self._orphan_session("owner001", ticket="2142"),
                self._orphan_session("orch0001", ticket="3789", is_orchestrator=True),
                self._orphan_session("leak0001", ticket="2524"),
            ],
            running=2,
        )

        line = self._status_line()

        assert "no occupied row owns: leak0001 (2524)" in line
        assert "orch0001" not in line
        assert "owner001" not in line

    def test_status_orphan_annotation_excludes_other_clients_sessions(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._seed_orphan_world(
            monkeypatch,
            [
                self._orphan_session("s2524"),
                self._orphan_session("elsewh01", client="other-client"),
            ],
        )

        line = self._status_line()

        assert "s2524" in line
        assert "elsewh01" not in line

    def test_status_orphan_annotation_caps_ids_with_more_suffix(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions = [
            self._orphan_session(
                f"orph{i:04d}", ticket=str(3000 + i), minutes_ago=60 - i
            )
            for i in range(7)
        ]
        self._seed_orphan_world(monkeypatch, sessions, running=7)

        line = self._status_line()

        for i in range(5):
            assert f"orph{i:04d} ({3000 + i})" in line
        assert "orph0005" not in line
        assert "(+2 more)" in line

    def test_status_orphan_annotation_falls_back_to_generic_text_when_all_owned(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._seed_orphan_world(
            monkeypatch, [self._orphan_session("owner001", ticket="2142")]
        )

        line = self._status_line()

        assert line.endswith(
            "[ORPHAN? — 2 session(s) counted against the ceiling"
            " vs 1 RUNNING row(s); run cw doctor]"
        )

    def test_status_orphan_annotation_falls_back_when_state_unreadable(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.config import state_file

        self._seed_orphan_world(monkeypatch, [self._orphan_session("s2524")])
        state_file().write_text("{not json", encoding="utf-8")

        line = self._status_line()

        assert line.endswith(
            "[ORPHAN? — 2 session(s) counted against the ceiling"
            " vs 1 RUNNING row(s); run cw doctor]"
        )

    def test_status_orphan_annotation_does_not_mutate_state_or_queue(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.config import dev_queue_file, state_file

        self._seed_orphan_world(
            monkeypatch,
            [
                self._orphan_session("owner001", ticket="2142"),
                self._orphan_session("s2524"),
            ],
        )
        before = state_file().read_bytes() + dev_queue_file().read_bytes()

        assert "s2524" in self._status_line()

        assert state_file().read_bytes() + dev_queue_file().read_bytes() == before


class TestDevQueueTasksPrState:
    """`cw dev-queue tasks` surfaces pr_state fields/column (#929)."""

    def test_tasks_json_includes_pr_state(self, tmp_config_dir: Path) -> None:
        import json as _json

        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, PrState, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-400",
                        client="attn-client",
                        status=QueueItemStatus.RUNNING,
                        pr_state=PrState(
                            state="OPEN",
                            ci_ok=False,
                            attention_state="ci_failing",
                        ),
                    )
                ]
            )
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "tasks", "--json"])
        assert result.exit_code == 0, result.output
        data = _json.loads(result.output)
        assert data[0]["pr_state"]["attention_state"] == "ci_failing"
        assert data[0]["pr_state"]["ci_ok"] is False

    def test_tasks_json_pr_state_none(self, tmp_config_dir: Path) -> None:
        import json as _json

        from cw.dev_queue import add_ticket
        from cw.models import TicketTask

        add_ticket(TicketTask(ticket_id="GEN-401", client="attn-client"))
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "tasks", "--json"])
        assert result.exit_code == 0, result.output
        data = _json.loads(result.output)
        assert data[0]["pr_state"] is None

    def test_tasks_json_includes_signoff_null_by_default(
        self, tmp_config_dir: Path
    ) -> None:
        """_task_to_dict's JSON contract carries a signoff key, null by default.

        See GitHub #990.
        """
        import json as _json

        from cw.dev_queue import add_ticket
        from cw.models import TicketTask

        add_ticket(TicketTask(ticket_id="GEN-402", client="attn-client"))
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "tasks", "--json"])
        assert result.exit_code == 0, result.output
        data = _json.loads(result.output)
        assert data[0]["signoff"] is None

    def test_tasks_json_includes_signoff_operator(self, tmp_config_dir: Path) -> None:
        """signoff='operator' round-trips through the JSON contract (#990)."""
        import json as _json

        from cw.dev_queue import add_ticket
        from cw.models import TicketTask

        add_ticket(
            TicketTask(ticket_id="GEN-403", client="attn-client", signoff="operator")
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "tasks", "--json"])
        assert result.exit_code == 0, result.output
        data = _json.loads(result.output)
        assert data[0]["signoff"] == "operator"

    def test_tasks_json_includes_salvage_no_sentinel_at_null_by_default(
        self, tmp_config_dir: Path
    ) -> None:
        """_task_to_dict's JSON contract carries a salvage_no_sentinel_at key,
        null by default. See GitHub #1638.
        """
        import json as _json

        from cw.dev_queue import add_ticket
        from cw.models import TicketTask

        add_ticket(TicketTask(ticket_id="GEN-406", client="attn-client"))
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "tasks", "--json"])
        assert result.exit_code == 0, result.output
        data = _json.loads(result.output)
        assert data[0]["salvage_no_sentinel_at"] is None

    def test_tasks_json_includes_salvage_no_sentinel_at_when_set(
        self, tmp_config_dir: Path
    ) -> None:
        """salvage_no_sentinel_at round-trips through the JSON contract as a
        non-null ISO string (#1638)."""
        import json as _json

        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, TicketTask

        stamp = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        with freeze_time(stamp):
            save_dev_queue(
                DevQueueStore(
                    tasks=[
                        TicketTask(
                            ticket_id="GEN-407",
                            client="attn-client",
                            salvage_no_sentinel_at=datetime.now(UTC),
                        )
                    ]
                )
            )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "tasks", "--json"])
        assert result.exit_code == 0, result.output
        data = _json.loads(result.output)
        assert data[0]["salvage_no_sentinel_at"] == "2026-01-01T12:00:00Z"

    def test_tasks_json_carries_the_full_stopped_without_sentinel_literal(
        self, tmp_config_dir: Path
    ) -> None:
        """#2135: the 24-character disposition survives the JSON contract whole.

        The human table cell is cut at 20 characters (``tasks.py``'s
        ``col_widths``), so it shows ``stopped_without_sent``; that truncation
        is accepted design and ``--json`` is the authoritative view.
        """
        import json as _json

        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-2135",
                        client="attn-client",
                        status=QueueItemStatus.BLOCKED_ON_USER,
                        disposition="stopped_without_sentinel",
                    )
                ]
            )
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "tasks", "--json"])
        assert result.exit_code == 0, result.output
        assert _json.loads(result.output)[0]["disposition"] == (
            "stopped_without_sentinel"
        )

        human = runner.invoke(main, ["dev-queue", "tasks"])
        assert human.exit_code == 0, human.output
        assert "stopped_without_sent" in human.output

    def test_tasks_human_has_attention_column(self, tmp_config_dir: Path) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, PrState, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-402",
                        client="attn-client",
                        status=QueueItemStatus.RUNNING,
                        pr_state=PrState(attention_state="changes_requested"),
                    )
                ]
            )
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        assert "ATTENTION" in result.output
        assert "changes_requested" in result.output

    @staticmethod
    def _seed_paged_row(
        *,
        attention_state: str | None = None,
        **session_overrides: object,
    ) -> None:
        """A RUNNING row owned by a STALE_45M session carrying a page key (#2153)."""
        from cw.dev_queue import save_dev_queue
        from cw.models import (
            DevQueueStore,
            LivenessBucket,
            PrState,
            QueueItemStatus,
            TicketTask,
        )
        from tests._shared.session_seeding import _make_daemon_session, _seed_sessions

        session_kwargs: dict[str, object] = {
            "id": "dead-1",
            "liveness_bucket": LivenessBucket.STALE_45M,
            "liveness_attention_evidence_key": "session_unresponsive|none|running",
            **session_overrides,
        }
        _seed_sessions(_make_daemon_session(**session_kwargs))
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-2153",
                        client="attn-client",
                        status=QueueItemStatus.RUNNING,
                        session_id="dead-1",
                        pr_state=(
                            PrState(attention_state=attention_state)
                            if attention_state is not None
                            else None
                        ),
                    )
                ]
            )
        )

    def test_tasks_human_shows_dead_session_paged(self, tmp_config_dir: Path) -> None:
        self._seed_paged_row()

        result = CliRunner().invoke(main, ["dev-queue", "tasks"])

        assert result.exit_code == 0, result.output
        assert "dead_session_paged" in result.output

    def test_dead_session_state_wins_over_pr_state(self, tmp_config_dir: Path) -> None:
        self._seed_paged_row(attention_state="changes_requested")

        result = CliRunner().invoke(main, ["dev-queue", "tasks"])

        assert result.exit_code == 0, result.output
        assert "dead_session_paged" in result.output
        assert "changes_requested" not in result.output

    @pytest.mark.parametrize(
        "session_overrides",
        [
            pytest.param({"liveness_attention_evidence_key": None}, id="no-key"),
            pytest.param({"liveness_bucket": "stale_30m"}, id="stale-30m"),
            pytest.param({"status": "completed"}, id="completed-session"),
        ],
    )
    def test_falls_back_to_pr_state(
        self, tmp_config_dir: Path, session_overrides: dict[str, object]
    ) -> None:
        self._seed_paged_row(attention_state="changes_requested", **session_overrides)

        result = CliRunner().invoke(main, ["dev-queue", "tasks"])

        assert result.exit_code == 0, result.output
        assert "dead_session_paged" not in result.output
        assert "changes_requested" in result.output

    def test_corrupt_state_file_fails_open_to_pr_state(
        self, tmp_config_dir: Path
    ) -> None:
        from cw.config import state_file

        self._seed_paged_row(attention_state="changes_requested")
        state_file().write_text("{not json")

        result = CliRunner().invoke(main, ["dev-queue", "tasks"])

        assert result.exit_code == 0, result.output
        assert "changes_requested" in result.output
        assert "dead_session_paged" not in result.output

    def test_json_and_needs_attn_count_unaffected(self, tmp_config_dir: Path) -> None:
        import json as _json

        from cw.cli.dev_queue.tasks import _count_needs_attn
        from cw.dev_queue import load_dev_queue

        self._seed_paged_row()

        result = CliRunner().invoke(main, ["dev-queue", "tasks", "--json"])

        assert result.exit_code == 0, result.output
        assert "dead_session_paged" not in result.output
        assert _json.loads(result.output)[0]["pr_state"] is None
        assert _count_needs_attn(load_dev_queue().tasks) == 0

    def test_dev_queue_tasks_human_output_shows_stale_gate_column(
        self, tmp_config_dir: Path
    ) -> None:
        """_print_tasks_human renders a STALE_GATE column sourced from
        t.stale_gate_detected_at (GitHub #1713)."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-1713",
                        client="attn-client",
                        status=QueueItemStatus.BLOCKED_ON_USER,
                        disposition="merge_pending",
                        stale_gate_detected_at=datetime(2026, 1, 1, tzinfo=UTC),
                    ),
                    TicketTask(
                        ticket_id="GEN-1714",
                        client="attn-client",
                        status=QueueItemStatus.PENDING,
                    ),
                ]
            )
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        assert "STALE_GATE" in result.output
        output_lines = [line for line in result.output.splitlines() if line.strip()]
        header_line, *data_lines = [
            line for line in output_lines if not line.startswith("-")
        ]
        # Isolate the STALE_GATE column specifically rather than a bare
        # substring-in-line check: every row's TicketTask field is a single
        # whitespace-free token (ids, statuses, "—" placeholders), so
        # splitting on whitespace and indexing by the header's column
        # position reliably extracts just that column's value, regardless
        # of what "—"/"yes" strings happen to appear in OTHER columns on
        # the same row (nearly every column on a bare PENDING task renders
        # "—" too, so a bare substring check would still pass even if the
        # STALE_GATE column itself were broken).
        stale_gate_index = header_line.split().index("STALE_GATE")
        rows_by_ticket = {
            line.split()[0]: line.split()[stale_gate_index] for line in data_lines
        }
        assert rows_by_ticket["GEN-1713"] == "yes"
        assert rows_by_ticket["GEN-1714"] == "—"

    def test_dev_queue_tasks_human_output_shows_blocked_on_column(
        self, tmp_config_dir: Path
    ) -> None:
        """#2321: a BLOCKED_ON column shows the PR a dependency hold waits on."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-2321",
                        client="attn-client",
                        status=QueueItemStatus.BLOCKED_ON_USER,
                        disposition="dependency_hold",
                        blocked_reason="dependency_unmerged",
                        blocked_on_pr=PrRef(number=88),
                    ),
                    TicketTask(
                        ticket_id="GEN-2322",
                        client="attn-client",
                        status=QueueItemStatus.PENDING,
                    ),
                ]
            )
        )
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        output_lines = [line for line in result.output.splitlines() if line.strip()]
        header_line, *data_lines = [
            line for line in output_lines if not line.startswith("-")
        ]
        index = header_line.split().index("BLOCKED_ON")
        cells = {line.split()[0]: line.split()[index] for line in data_lines}
        assert cells["GEN-2321"] == "#88"
        assert cells["GEN-2322"] == "—"

    def test_dev_queue_tasks_human_output_shows_cross_repo_blocked_on_ref(
        self, tmp_config_dir: Path
    ) -> None:
        """#3634: the widened BLOCKED_ON cell prints a cross-repo ref whole."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        def _held(ticket_id: str, ref: object) -> TicketTask:
            return TicketTask.model_validate(
                {
                    "ticket_id": ticket_id,
                    "client": "attn-client",
                    "status": QueueItemStatus.BLOCKED_ON_USER,
                    "disposition": "dependency_hold",
                    "blocked_reason": "dependency_unmerged",
                    "blocked_on_pr": ref,
                }
            )

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _held("GEN-3634", {"repo": "acme/widgets", "number": 2323}),
                    _held("GEN-3635", 88),
                ]
            )
        )
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        output_lines = [line for line in result.output.splitlines() if line.strip()]
        header_line, *data_lines = [
            line for line in output_lines if not line.startswith("-")
        ]
        index = header_line.split().index("BLOCKED_ON")
        cells = {line.split()[0]: line.split()[index] for line in data_lines}
        assert cells["GEN-3634"] == "acme/widgets#2323"
        assert cells["GEN-3635"] == "#88"

    def test_dev_queue_tasks_human_output_renders_pr_column_as_number(
        self, tmp_config_dir: Path
    ) -> None:
        """The PR column shows ``#N`` rather than a 10-char URL prefix (#2740);
        an unparseable value falls back to its truncated text, None to ``—``,
        and ``tasks --json`` keeps the full URL."""
        import json as _json

        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        url = "https://github.com/acme/widgets/pull/2740"
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-url",
                        client="attn-client",
                        status=QueueItemStatus.BLOCKED_ON_USER,
                        disposition="stale_dispatch_gate",
                        pr_url=url,
                    ),
                    TicketTask(
                        ticket_id="GEN-odd",
                        client="attn-client",
                        status=QueueItemStatus.COMPLETED,
                        pr_url="not-a-pr-url-at-all",
                    ),
                    TicketTask(
                        ticket_id="GEN-none",
                        client="attn-client",
                        status=QueueItemStatus.PENDING,
                    ),
                ]
            )
        )
        runner = CliRunner()

        result = runner.invoke(main, ["dev-queue", "tasks"])

        assert result.exit_code == 0, result.output
        output_lines = [line for line in result.output.splitlines() if line.strip()]
        header_line, *data_lines = [
            line for line in output_lines if not line.startswith("-")
        ]
        pr_index = header_line.split().index("PR")
        rows_by_ticket = {
            line.split()[0]: line.split()[pr_index] for line in data_lines
        }
        assert rows_by_ticket == {
            "GEN-url": "#2740",
            "GEN-odd": "not-a-pr-u",
            "GEN-none": "—",
        }

        as_json = runner.invoke(main, ["dev-queue", "tasks", "--json"])
        assert as_json.exit_code == 0, as_json.output
        by_ticket = {row["ticket_id"]: row for row in _json.loads(as_json.output)}
        assert by_ticket["GEN-url"]["pr_url"] == url

    def test_tasks_json_and_human_surface_blocked_reason(
        self, tmp_config_dir: Path
    ) -> None:
        """_task_to_dict carries blocked_reason and the human table's REASON
        column renders it (GitHub #1511)."""
        import json as _json

        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-404",
                        client="attn-client",
                        status=QueueItemStatus.BLOCKED_ON_USER,
                        disposition="blocked",
                        blocked_reason="plan_unreviewable",
                    )
                ]
            )
        )
        runner = CliRunner()

        json_result = runner.invoke(main, ["dev-queue", "tasks", "--json"])
        assert json_result.exit_code == 0, json_result.output
        data = _json.loads(json_result.output)
        assert data[0]["blocked_reason"] == "plan_unreviewable"

        human_result = runner.invoke(main, ["dev-queue", "tasks"])
        assert human_result.exit_code == 0, human_result.output
        assert "REASON" in human_result.output
        assert "plan_unreviewable" in human_result.output
        # A registered reason is never flagged (#2097).
        assert "?plan_unreviewable" not in human_result.output

    def test_tasks_human_renders_advisory_note_when_no_blocked_reason(
        self, tmp_config_dir: Path
    ) -> None:
        """REASON falls back to advisory_note on a non-parked row (#1762).

        ``blocked_reason`` is stamped only on terminal transitions, so it can
        never carry a signal about an ordinary RUNNING row — which is exactly
        the row an operator needs the session-id-mismatch advisory for.
        """
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-1762",
                        client="attn-client",
                        status=QueueItemStatus.RUNNING,
                        session_id="deadbeef",
                        advisory_note="?session_mismatch",
                    )
                ]
            )
        )
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        assert "?session_mismatch" in result.output

    def test_tasks_human_blocked_reason_wins_over_advisory_note(
        self, tmp_config_dir: Path
    ) -> None:
        """A parked row renders its blocker reason, never a stale note (#1762)."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-1762P",
                        client="attn-client",
                        status=QueueItemStatus.BLOCKED_ON_USER,
                        disposition="blocked",
                        blocked_reason="plan_unreviewable",
                        advisory_note="?session_mismatch",
                    )
                ]
            )
        )
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        assert "plan_unreviewable" in result.output
        assert "?session_mismatch" not in result.output

    def test_tasks_human_flags_an_unregistered_blocked_reason(
        self, tmp_config_dir: Path
    ) -> None:
        """REASON prefixes an unregistered reason with `?` (GitHub #2097).

        A prefix, not a suffix, so the flag survives the column's 20-char
        truncation -- the long invented reason is exactly the case that
        motivated the flag.
        """
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-2097",
                        client="attn-client",
                        status=QueueItemStatus.BLOCKED_ON_USER,
                        disposition="blocked",
                        blocked_reason="stale_branch_restart_directed",
                    )
                ]
            )
        )
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        # 20-char column: the reason is cut, the leading `?` survives.
        assert "?stale_branch_restar" in result.output
        assert "stale_branch_restart_directed" not in result.output

    def test_tasks_human_does_not_flag_a_freeform_blocked_reason(
        self, tmp_config_dir: Path
    ) -> None:
        """An `x_`-prefixed reason declares itself freeform — no flag (#2097)."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-2097X",
                        client="attn-client",
                        status=QueueItemStatus.BLOCKED_ON_USER,
                        disposition="blocked",
                        blocked_reason="x_producer_local",
                    )
                ]
            )
        )
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        assert "x_producer_local" in result.output
        assert "?x_producer_local" not in result.output

    def test_tasks_human_does_not_flag_dependency_unmerged_blocked_reason(
        self, tmp_config_dir: Path
    ) -> None:
        """`dependency_unmerged` is a known reason -- no `?` flag (#2260)."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-2260",
                        client="attn-client",
                        status=QueueItemStatus.BLOCKED_ON_USER,
                        disposition="awaiting_operator",
                        blocked_reason="dependency_unmerged",
                    )
                ]
            )
        )
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        assert "dependency_unmerged" in result.output
        assert "?dependency_unmerged" not in result.output

    def test_tasks_human_does_not_flag_impl_comments_unreadable_regress_blocked_reason(
        self, tmp_config_dir: Path
    ) -> None:
        """`impl_comments_unreadable_after_regress` is a known reason -- no `?`
        flag (#2415). The REASON column truncates to 20 chars regardless of
        recognition, so this reason (39 chars, unlike the 20-char
        `dependency_unmerged`) never appears in full -- assert on the
        truncated cell instead."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-2415",
                        client="attn-client",
                        status=QueueItemStatus.BLOCKED_ON_USER,
                        disposition="awaiting_operator",
                        blocked_reason=IMPL_COMMENTS_UNREADABLE_AFTER_REGRESS_BLOCKER_REASON,
                    )
                ]
            )
        )
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        reason_prefix = IMPL_COMMENTS_UNREADABLE_AFTER_REGRESS_BLOCKER_REASON[:20]
        assert reason_prefix in result.output
        assert f"?{reason_prefix}" not in result.output

    def test_tasks_human_renders_em_dash_for_absent_blocked_reason(
        self, tmp_config_dir: Path
    ) -> None:
        """No blocker reason keeps the pre-#2097 em-dash placeholder."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, TicketTask

        save_dev_queue(
            DevQueueStore(tasks=[TicketTask(ticket_id="GEN-0", client="attn-client")])
        )
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        assert "—" in result.output

    def test_tasks_json_includes_scope_hint_large(self, tmp_config_dir: Path) -> None:
        """_task_to_dict carries scope_hint through the JSON contract (#1618)."""
        import json as _json

        from cw.dev_queue import add_ticket
        from cw.models import TicketTask

        add_ticket(
            TicketTask(ticket_id="GEN-405", client="attn-client", scope_hint="large")
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "tasks", "--json"])
        assert result.exit_code == 0, result.output
        data = _json.loads(result.output)
        assert data[0]["scope_hint"] == "large"

    def test_tasks_json_field_drift_guard(self, tmp_config_dir: Path) -> None:
        """_task_to_dict's JSON output must not silently drop fields (#1618)."""
        import json as _json

        from cw.dev_queue import add_ticket
        from cw.models import TicketTask

        add_ticket(TicketTask(ticket_id="GEN-406", client="attn-client"))
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "tasks", "--json"])
        assert result.exit_code == 0, result.output
        data = _json.loads(result.output)
        # #4042: an unconfigured row lacks exactly the recovery-only fields.
        missing = set(TicketTask.model_fields.keys()) - set(data[0].keys())
        assert missing == RECOVERY_ONLY_FIELDS, (
            f"tasks --json is missing fields: {sorted(missing)}"
        )

    def test_tasks_json_projects_blocked_on_pr_to_int_with_repo(
        self, tmp_config_dir: Path
    ) -> None:
        """#3634 R6: tasks --json keeps an int blocked_on_pr plus blocked_on_repo."""
        import json as _json

        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-1", client="c", blocked_on_pr=PrRef(number=88)
                    ),
                    TicketTask.model_validate(
                        {
                            "ticket_id": "GEN-2",
                            "client": "c",
                            "blocked_on_pr": {"repo": "acme/widgets", "number": 2323},
                        }
                    ),
                    TicketTask(ticket_id="GEN-3", client="c"),
                ]
            )
        )
        result = CliRunner().invoke(main, ["dev-queue", "tasks", "--json"])
        assert result.exit_code == 0, result.output
        rows = {row["ticket_id"]: row for row in _json.loads(result.output)}
        assert rows["GEN-1"]["blocked_on_pr"] == 88
        assert isinstance(rows["GEN-1"]["blocked_on_pr"], int)
        assert rows["GEN-1"]["blocked_on_repo"] is None
        assert rows["GEN-2"]["blocked_on_pr"] == 2323
        assert isinstance(rows["GEN-2"]["blocked_on_pr"], int)
        assert rows["GEN-2"]["blocked_on_repo"] == "acme/widgets"
        assert rows["GEN-3"]["blocked_on_pr"] is None
        assert rows["GEN-3"]["blocked_on_repo"] is None
        dumped_fields = set(TicketTask.model_fields) - RECOVERY_ONLY_FIELDS
        expected_keys = dumped_fields | {"blocked_on_repo"}
        assert all(set(row) == expected_keys for row in rows.values())

    def test_tasks_human_table_operator_relevant_fields_present(
        self, tmp_config_dir: Path
    ) -> None:
        """Human table surfaces scope_hint/computed_scope_tier/stage (#1618)."""
        from cw.dev_queue import add_ticket
        from cw.models import TicketTask

        add_ticket(
            TicketTask(ticket_id="GEN-407", client="attn-client", scope_hint="large")
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        for header in ("SCOPE_HINT", "COMPUTED_SCOPE_TIER", "STAGE"):
            assert header in result.output
        assert "large" in result.output


# ---------------------------------------------------------------------------
# TestDevQueueWait (GitHub issue #474)
# ---------------------------------------------------------------------------


_NEXT_WIDTH = 44
_HUMAN = "HUMAN GATE: approve"
_OVERRIDE_CELL = 'approve --override-must-fix --reason "<why>"'


def _next_cells(output: str) -> list[str]:
    """The NEXT column of a ``dev-queue tasks`` table, by header offset."""
    lines = [line for line in output.splitlines() if line.strip()]
    header, *rest = [line for line in lines if not line.startswith("-")]
    start = header.index("NEXT")
    return [line[start:].strip() for line in rest]


class TestDevQueueTasksNextColumn:
    """#2692: ``tasks`` shows each row's first legal command (NEXT column)."""

    @pytest.mark.parametrize(
        ("case_id", "cell"),
        [
            ("rule0_signoff", _HUMAN),
            ("rule0_finalize_gate_held", _HUMAN),
            ("rule0_finalize_held_no_session", "HUMAN GATE: requeue --stage review"),
            ("rule0_scope_hint_large_approval_gate", _HUMAN),
            ("rule9_review_gate", "approve"),
            ("rule9_approval_gate_disposition", "approve"),
            ("rule2_pending", "wait"),
            ("rule3_running", "wait"),
            ("rule7_salvage_parked", "unblock"),
            ("rule10_plain_blocked_no_session", "requeue"),
            ("rule4_completed", "requeue --from-completed"),
            ("rule6a_must_fix_override_recorded", "requeue --stage finalize"),
            ("rule5_scope_drift_no_session", "approve --scope-drift <paths>"),
            ("rule6_must_fix_no_session", _OVERRIDE_CELL),
            ("rule6a_scope_hint_large_ship_dropped", _OVERRIDE_CELL),
            ("rule6b_attempt_cap_blocked", "requeue --reset-attempts"),
        ],
    )
    def test_cell(self, tmp_config_dir: Path, case_id: str, cell: str) -> None:
        from tests._ticket_view_helpers import CASES, seed_queue

        case = CASES[case_id]
        session = case.session()
        seed_queue([case.task], [session] if session is not None else [])
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        assert _next_cells(result.output) == [cell]

    @pytest.mark.parametrize(
        "arm",
        ["lane_finalize_gate", "lane_signoff", "global", "unparseable", "invalid"],
    )
    def test_resolved_opt_in_drops_the_finalize_jump(
        self, tmp_config_dir: Path, tmp_path: Path, arm: str
    ) -> None:
        from tests._ticket_view_helpers import CASES, seed_queue, write_lane_client

        if arm == "lane_finalize_gate":
            write_lane_client("acme", tmp_path / "ws", finalize_gate="manual")
        elif arm == "lane_signoff":
            write_lane_client("acme", tmp_path / "ws", signoff="operator")
        else:
            orchestrator_config_file().parent.mkdir(parents=True, exist_ok=True)
            orchestrator_config_file().write_text(
                {
                    "global": "default_finalize_gate: manual\n",
                    "unparseable": "default_finalize_gate: [not, valid\n",
                    "invalid": "default_finalize_gate: sometimes\n",
                }[arm]
            )
        seed_queue([CASES["rule6a_must_fix_override_recorded"].task])
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        assert _next_cells(result.output) == [_OVERRIDE_CELL]

    def test_nothing_armed_keeps_the_finalize_jump(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from tests._ticket_view_helpers import CASES, seed_queue, write_lane_client

        write_lane_client("acme", tmp_path / "ws")
        seed_queue([CASES["rule6a_must_fix_override_recorded"].task])
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert _next_cells(result.output) == ["requeue --stage finalize"]

    def test_lane_without_finalize_gets_a_plain_requeue_cell(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#2765: no ship-step jump for a lane whose pipeline lacks finalize."""
        from cw.models import DEFAULT_LANE
        from tests._ticket_view_helpers import CASES, seed_queue, write_lane_client

        write_lane_client(
            "acme",
            tmp_path / "ws",
            lane_stages={DEFAULT_LANE: ("plan", "impl", "review")},
        )
        seed_queue([CASES["rule6a_must_fix_override_recorded"].task])
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        assert _next_cells(result.output) == ["requeue"]

    def test_every_first_command_fits_the_column(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.cli.dev_queue.tasks import _next_cell
        from cw.dev_queue.next_commands import (
            HUMAN_GATE_CELL_LABEL,
            compact_command,
            is_human_gate_command,
            next_commands,
        )
        from cw.ticket_view import ViewSources
        from tests._ticket_view_helpers import CASES, write_lane_client

        # Every stage a CASES row sits at is in the pipeline, so each row's
        # position is interior or terminal and case.expected[0] is the cell.
        write_lane_client(
            "acme",
            tmp_path / "ws",
            client_stages=["plan", "harden", "impl", "review", "finalize"],
        )
        for case_id, case in CASES.items():
            session = case.session()
            sessions_by_id = {session.id: session} if session is not None else {}
            cell = _next_cell(case.task, sessions_by_id, ViewSources())
            first = next_commands(case.task, session=session)[0]
            bare = compact_command(case.task, case.expected[0])
            expected = (
                f"{HUMAN_GATE_CELL_LABEL}{bare}"
                if is_human_gate_command(case.task, first)
                else bare
            )
            assert cell == expected, case_id
            assert len(cell) <= _NEXT_WIDTH, case_id

    @pytest.mark.parametrize(
        ("overrides", "last_result", "cell"),
        [
            ({}, {"status": "review_pending_approval"}, "requeue --stage finalize"),
            (
                {"scope_hint": "large"},
                {"status": "review_pending_approval"},
                "HUMAN GATE: requeue --stage finalize",
            ),
            (
                {"scope_hint": "large", "stage": "review"},
                {"status": "stage_complete"},
                "HUMAN GATE: requeue --stage review",
            ),
            ({"stage": "harden"}, {"status": "review_pending_approval"}, "show"),
        ],
    )
    def test_position_resolved_cells(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        overrides: dict[str, object],
        last_result: dict[str, object],
        cell: str,
    ) -> None:
        """#2760: the cell matches what the verbs accept at the resolved position."""
        from tests._ticket_view_helpers import (
            bound_session_for,
            make_blocked,
            seed_queue,
            write_lane_client,
        )

        write_lane_client("acme", tmp_path / "ws")
        kwargs: dict[str, object] = {
            "stage": "finalize",
            "disposition": "review_pending_approval",
        }
        kwargs.update(overrides)
        task = make_blocked(**kwargs)
        seed_queue([task], [bound_session_for(task, last_result=last_result)])
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        assert _next_cells(result.output) == [cell]
        assert len(cell) <= _NEXT_WIDTH

    def test_unreadable_client_config_falls_back(self, tmp_config_dir: Path) -> None:
        from tests._ticket_view_helpers import (
            bound_session_for,
            make_blocked,
            seed_queue,
        )

        clients_file().parent.mkdir(parents=True, exist_ok=True)
        clients_file().write_text("clients: [not, valid\n")
        task = make_blocked(stage="finalize")
        seed_queue(
            [task],
            [
                bound_session_for(
                    task, last_result={"status": "review_pending_approval"}
                )
            ],
        )
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        assert _next_cells(result.output) == ["approve"]

    def test_raising_client_read_is_armed_and_interior(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests._ticket_view_helpers import (
            CASES,
            bound_session_for,
            make_blocked,
            seed_queue,
            write_lane_client,
        )

        write_lane_client("acme", tmp_path / "ws")

        def _fail(_name: str) -> object:
            msg = "disk"
            raise OSError(msg)

        monkeypatch.setattr("cw.ticket_view.get_effective_client", _fail)
        must_fix = CASES["rule6a_must_fix_override_recorded"].task
        gate = make_blocked(ticket_id="ACM-2", stage="finalize")
        seed_queue(
            [must_fix, gate],
            [
                bound_session_for(
                    gate, last_result={"status": "review_pending_approval"}
                )
            ],
        )
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        # Opt-in fails closed (armed: no finalize jump); position fails soft.
        assert sorted(_next_cells(result.output)) == sorted([_OVERRIDE_CELL, "approve"])

    def test_json_is_unchanged_and_reads_no_config(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json as _json

        from tests._ticket_view_helpers import CASES, seed_queue

        def _boom(*_a: object, **_kw: object) -> object:
            msg = "tasks --json must not read orchestrator config"
            raise AssertionError(msg)

        monkeypatch.setattr("cw.ticket_view.load_orchestrator_config", _boom)
        task = CASES["rule6a_must_fix_override_recorded"].task
        seed_queue([task])
        result = CliRunner().invoke(main, ["dev-queue", "tasks", "--json"])
        assert result.exit_code == 0, result.output
        # #3634: the one additive key the tasks --json projection carries.
        expected = {**task.model_dump(mode="json"), "blocked_on_repo": None}
        assert _json.loads(result.output) == [expected]


def _unproductive_cells(output: str) -> list[str]:
    """The UNPRODUCTIVE column of a ``dev-queue tasks`` table, by header offset."""
    lines = [line for line in output.splitlines() if line.strip()]
    header, *rest = [line for line in lines if not line.startswith("-")]
    start, end = header.index("UNPRODUCTIVE"), header.index("LANE")
    return [line[start:end].strip() for line in rest]


class TestDevQueueTasksUnproductiveColumn:
    """#2695: the UNPRODUCTIVE cell shows ``unproductive_attempts/ceiling``."""

    @staticmethod
    def _tasks_cells(unproductive_attempts: int) -> list[str]:
        from tests._ticket_view_helpers import make_task, seed_queue

        seed_queue([make_task(unproductive_attempts=unproductive_attempts)])
        result = CliRunner().invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0, result.output
        return _unproductive_cells(result.output)

    def test_configured_client_without_override_shows_the_default(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from tests._ticket_view_helpers import write_lane_client

        write_lane_client("acme", tmp_path / "ws")
        assert self._tasks_cells(0) == ["0/10"]

    def test_lane_override_is_shown(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        from tests._ticket_view_helpers import write_lane_client

        write_lane_client("acme", tmp_path / "ws", attempt_ceiling=25)
        assert self._tasks_cells(3) == ["3/25"]

    def test_disabled_ceiling_shows_none(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from tests._ticket_view_helpers import write_lane_client

        write_lane_client("acme", tmp_path / "ws", attempt_ceiling=False)
        assert self._tasks_cells(3) == ["3/none"]

    def test_unconfigured_client_falls_back_to_the_global_ceiling(
        self, tmp_config_dir: Path
    ) -> None:
        orchestrator_config_file().parent.mkdir(parents=True, exist_ok=True)
        orchestrator_config_file().write_text("global_attempt_ceiling: 7\n")
        assert self._tasks_cells(2) == ["2/7"]

    def test_unresolvable_ceiling_shows_a_question_mark(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[object] = []

        def _boom(*args: object, **_kw: object) -> int | None:
            calls.append(args)
            msg = "ceiling unreadable"
            raise CwError(msg)

        monkeypatch.setattr("cw.cli.dev_queue.tasks.resolve_attempt_ceiling", _boom)
        assert self._tasks_cells(3) == ["3/?"]
        assert len(calls) == 1

    def test_unparseable_orchestrator_config_shows_a_question_mark(
        self, tmp_config_dir: Path
    ) -> None:
        orchestrator_config_file().parent.mkdir(parents=True, exist_ok=True)
        orchestrator_config_file().write_text("default_finalize_gate: [not, valid\n")
        assert self._tasks_cells(3) == ["3/?"]

    def test_json_carries_no_ceiling_key(self, tmp_config_dir: Path) -> None:
        import json as _json

        from tests._ticket_view_helpers import make_task, seed_queue

        task = make_task(unproductive_attempts=3)
        seed_queue([task])
        result = CliRunner().invoke(main, ["dev-queue", "tasks", "--json"])
        assert result.exit_code == 0, result.output
        # #3634: the one additive key the tasks --json projection carries.
        expected = {**task.model_dump(mode="json"), "blocked_on_repo": None}
        assert _json.loads(result.output) == [expected]


class TestDevQueueWait:
    """Tests for ``cw dev-queue wait``."""

    def _seed_task(
        self,
        tmp_config_dir: Path,
        ticket_id: str,
        status: QueueItemStatus,
        session_id: str | None = "sess-wait",
    ) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, TicketTask

        store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=ticket_id,
                    client="genhealth",
                    status=status,
                    session_id=session_id,
                )
            ]
        )
        save_dev_queue(store)

    def test_wait_completed_exit_0(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """COMPLETED ticket → exit 0."""
        from cw.cli.dev_queue._group import _WAIT_EXIT_FAILED
        from cw.models import QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="GEN-10",
            client="genhealth",
            status=QueueItemStatus.COMPLETED,
            session_id="sess-10",
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.wait_for_terminal",
            lambda _ticket_id, _client, **_kw: task,
        )
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "wait", "GEN-10", "--client", "genhealth"]
        )
        assert result.exit_code == 0, result.output
        assert _WAIT_EXIT_FAILED != 0  # sanity: 0 is distinct from FAILED

    def test_wait_failed_exit_1(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """FAILED ticket → exit _WAIT_EXIT_FAILED (1)."""
        from cw.cli.dev_queue._group import _WAIT_EXIT_FAILED
        from cw.models import QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="GEN-11",
            client="genhealth",
            status=QueueItemStatus.FAILED,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.wait_for_terminal",
            lambda _ticket_id, _client, **_kw: task,
        )
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "wait", "GEN-11", "--client", "genhealth"]
        )
        assert result.exit_code == _WAIT_EXIT_FAILED

    def test_wait_cancelled_exit_1(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CANCELLED ticket → exit _WAIT_EXIT_FAILED (1)."""
        from cw.cli.dev_queue._group import _WAIT_EXIT_FAILED
        from cw.models import QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="GEN-12",
            client="genhealth",
            status=QueueItemStatus.CANCELLED,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.wait_for_terminal",
            lambda _ticket_id, _client, **_kw: task,
        )
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "wait", "GEN-12", "--client", "genhealth"]
        )
        assert result.exit_code == _WAIT_EXIT_FAILED

    def test_wait_blocked_on_user_exit_2(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """BLOCKED_ON_USER with no reap_proposed_at → exit _WAIT_EXIT_BLOCKED (2)."""
        from cw.cli.dev_queue._group import _WAIT_EXIT_BLOCKED
        from cw.models import QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="GEN-13",
            client="genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.wait_for_terminal",
            lambda _ticket_id, _client, **_kw: task,
        )
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "wait", "GEN-13", "--client", "genhealth"]
        )
        assert result.exit_code == _WAIT_EXIT_BLOCKED

    def test_wait_exits_4_on_awaiting_signoff(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AWAITING_OPERATOR_SIGNOFF ticket -> exit _WAIT_EXIT_HUMAN_GATE (4, #990)."""
        from cw.cli.dev_queue._group import _WAIT_EXIT_HUMAN_GATE
        from cw.models import QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="GEN-990",
            client="genhealth",
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.wait_for_terminal",
            lambda _ticket_id, _client, **_kw: task,
        )
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "wait", "GEN-990", "--client", "genhealth"]
        )
        assert result.exit_code == _WAIT_EXIT_HUMAN_GATE
        assert _WAIT_EXIT_HUMAN_GATE == 4

    def test_wait_blocked_on_user_exit_unchanged_regression(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: adding the signoff exit code leaves BLOCKED_ON_USER's
        exit (_WAIT_EXIT_BLOCKED, 2) unchanged."""
        from cw.cli.dev_queue._group import _WAIT_EXIT_BLOCKED, _WAIT_EXIT_HUMAN_GATE
        from cw.models import QueueItemStatus, TicketTask

        assert _WAIT_EXIT_BLOCKED != _WAIT_EXIT_HUMAN_GATE

        task = TicketTask(
            ticket_id="GEN-14",
            client="genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.wait_for_terminal",
            lambda _ticket_id, _client, **_kw: task,
        )
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "wait", "GEN-14", "--client", "genhealth"]
        )
        assert result.exit_code == _WAIT_EXIT_BLOCKED

    def test_wait_blocked_on_user_reap_proposed_exit_attention(
        self, tmp_config_dir: Path
    ) -> None:
        """BLOCKED_ON_USER with reap_proposed_at set → ATTENTION (exit 3, #542 fix)."""
        import pathlib

        from cw.cli.dev_queue._group import _WAIT_EXIT_ATTENTION
        from cw.dev_queue import save_dev_queue
        from cw.models import (
            DevQueueStore,
            QueueItemStatus,
            SessionPurpose,
            SessionStatus,
            TicketTask,
        )

        sess = Session(
            id="reap-sess-42",
            name="genhealth/auto-dev/GEN-542",
            client="genhealth",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=pathlib.Path("/tmp/ws"),
            reap_proposed_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        save_state(CwState(sessions=[sess]))

        store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="GEN-542",
                    client="genhealth",
                    status=QueueItemStatus.BLOCKED_ON_USER,
                    session_id="reap-sess-42",
                )
            ]
        )
        save_dev_queue(store)

        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "wait", "GEN-542", "--client", "genhealth"]
        )
        assert result.exit_code == _WAIT_EXIT_ATTENTION

    def test_wait_timeout_exit_124(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """TimeoutError from wait_for_terminal → exit _WAIT_EXIT_TIMEOUT (124)."""
        from cw.cli.dev_queue._group import _WAIT_EXIT_TIMEOUT

        def _raise_timeout(ticket_id: str, client: str, *, timeout: float) -> None:
            raise TimeoutError

        monkeypatch.setattr("cw.cli.dev_queue.wait.wait_for_terminal", _raise_timeout)
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "wait", "GEN-14", "--client", "genhealth"]
        )
        assert result.exit_code == _WAIT_EXIT_TIMEOUT

    def test_wait_json_output_shape(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--json emits all 4 required keys with correct values."""
        import json as _json

        from cw.models import QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="GEN-15",
            client="genhealth",
            status=QueueItemStatus.COMPLETED,
            session_id="sess-15",
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.wait_for_terminal",
            lambda _ticket_id, _client, **_kw: task,
        )
        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-15", "--client", "genhealth", "--json"],
        )
        assert result.exit_code == 0, result.output
        payload = _json.loads(result.output.strip())
        assert payload["ticket_id"] == "GEN-15"
        assert payload["client"] == "genhealth"
        assert payload["status"] == "completed"
        assert payload["session_id"] == "sess-15"

    def test_wait_json_session_id_null(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--json emits session_id: null (not omitted) when session_id is None."""
        import json as _json

        from cw.models import QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="GEN-16",
            client="genhealth",
            status=QueueItemStatus.FAILED,
            session_id=None,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.wait_for_terminal",
            lambda _ticket_id, _client, **_kw: task,
        )
        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-16", "--client", "genhealth", "--json"],
        )
        from cw.cli.dev_queue._group import _WAIT_EXIT_FAILED

        assert result.exit_code == _WAIT_EXIT_FAILED
        payload = _json.loads(result.output.strip())
        assert "session_id" in payload
        assert payload["session_id"] is None

    def test_wait_json_timeout(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--json on timeout emits status=timeout with session_id: null."""
        import json as _json

        from cw.cli.dev_queue._group import _WAIT_EXIT_TIMEOUT

        def _raise_timeout(ticket_id: str, client: str, *, timeout: float) -> None:
            raise TimeoutError

        monkeypatch.setattr("cw.cli.dev_queue.wait.wait_for_terminal", _raise_timeout)
        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "wait",
                "GEN-17",
                "--client",
                "genhealth",
                "--json",
            ],
        )
        assert result.exit_code == _WAIT_EXIT_TIMEOUT
        payload = _json.loads(result.output.strip())
        assert payload["status"] == "timeout"
        assert payload["session_id"] is None

    def test_wait_timeout_option_wiring(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--timeout value is forwarded to wait_for_terminal."""
        from cw.models import QueueItemStatus, TicketTask

        captured: list[float] = []
        task = TicketTask(
            ticket_id="GEN-18",
            client="genhealth",
            status=QueueItemStatus.COMPLETED,
        )

        def _capture(ticket_id: str, client: str, *, timeout: float) -> TicketTask:
            captured.append(timeout)
            return task

        monkeypatch.setattr("cw.cli.dev_queue.wait.wait_for_terminal", _capture)
        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "wait",
                "GEN-18",
                "--client",
                "genhealth",
                "--timeout",
                "42",
            ],
        )
        assert result.exit_code == 0, result.output
        assert captured == [42.0]

    def test_wait_exit_codes_match_constants(self) -> None:
        """Named exit-code constants have the expected integer values."""
        from cw.cli.dev_queue._group import (
            _WAIT_EXIT_BLOCKED,
            _WAIT_EXIT_FAILED,
            _WAIT_EXIT_HUMAN_GATE,
            _WAIT_EXIT_STUCK,
            _WAIT_EXIT_TIMEOUT,
        )

        assert _WAIT_EXIT_FAILED == 1
        assert _WAIT_EXIT_BLOCKED == 2
        assert _WAIT_EXIT_HUMAN_GATE == 4
        assert _WAIT_EXIT_STUCK == 5
        assert _WAIT_EXIT_TIMEOUT == 124


# ---------------------------------------------------------------------------
# TestDevQueueApproveCli (RFC 0007 Phase 3, #990)
# ---------------------------------------------------------------------------


class TestDevQueueApproveCli:
    """CLI-level stdout messaging for ``cw dev-queue approve`` (#990)."""

    @pytest.fixture(autouse=True)
    def _operator_machine(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _enter_operator_machine(monkeypatch, tmp_path)

    def _seed_review_pending(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        *,
        signoff: bool,
        reviewed_sha: str | None = None,
    ) -> None:
        from cw.config import save_state
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus

        ws = tmp_path / "ws"
        self._seed_client(tmp_config_dir, tmp_path)

        task = TicketTask(
            ticket_id="ACME-1",
            client="acme",
            stage=Stage.REVIEW,
            status=QueueItemStatus.BLOCKED_ON_USER,
            session_id="sess-approve-cli",
            signoff="operator" if signoff else None,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        last_result: dict[str, object] = {"status": "review_pending_approval"}
        if reviewed_sha is not None:
            last_result["review"] = {"reviewed_sha": reviewed_sha}
        session = Session(
            id="sess-approve-cli",
            name="acme/impl-1",
            client="acme",
            purpose=SessionPurpose.IMPL,
            workspace_path=ws,
            last_result=last_result,
        )
        save_state(CwState(sessions=[session]))

    _REVIEWED_SHA = "abcdef0123456789abcdef0123456789abcdef01"
    _RECORDED = "Review approval recorded for ACME-1 (acme): approver_kind=operator,"

    @pytest.mark.parametrize("signoff", [False, True])
    def test_review_approve_prints_recorded_head(
        self, tmp_config_dir: Path, tmp_path: Path, signoff: bool
    ) -> None:
        """#2767: the direct advance and the signoff re-route both say which
        reviewed head the approval is bound to and what finalize will accept."""
        self._seed_review_pending(
            tmp_config_dir, tmp_path, signoff=signoff, reviewed_sha=self._REVIEWED_SHA
        )
        result = CliRunner().invoke(
            main, ["dev-queue", "approve", "ACME-1", "--client", "acme"]
        )
        assert result.exit_code == 0, result.output
        assert f"{self._RECORDED} reviewed head abcdef012345." in result.output
        assert "nothing but merges of the default branch" in result.output
        assert self._REVIEWED_SHA not in result.output
        assert ("awaiting operator signoff" in result.output) is signoff

    def test_review_approve_without_reviewed_sha_says_finalize_will_park(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#2767: a sentinel with no reviewed head gets the None-SHA wording."""
        self._seed_review_pending(tmp_config_dir, tmp_path, signoff=False)
        result = CliRunner().invoke(
            main, ["dev-queue", "approve", "ACME-1", "--client", "acme"]
        )
        assert result.exit_code == 0, result.output
        assert (
            f"{self._RECORDED} reviewed head <not reported by the review sentinel>."
            in result.output
        )
        assert "Finalize cannot match a head to it" in result.output

    def test_review_approve_says_when_the_audit_event_was_not_written(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#2767: a failed audit event keeps the approval, exits 0, and says so."""
        self._seed_review_pending(
            tmp_config_dir, tmp_path, signoff=False, reviewed_sha=self._REVIEWED_SHA
        )

        def _fail_scope_event(*_args: object, **_kwargs: object) -> None:
            message = "event inbox unavailable"
            raise OSError(message)

        monkeypatch.setattr(
            "cw.dev_queue.approval_audit.record_event", _fail_scope_event
        )
        result = CliRunner().invoke(
            main, ["dev-queue", "approve", "ACME-1", "--client", "acme"]
        )
        assert result.exit_code == 0, result.output
        assert f"{self._RECORDED} reviewed head abcdef012345." in result.output
        assert "its audit event was not written" in result.output
        assert "the approval stands" in result.output

    def test_result_without_review_keys_prints_no_recorded_line(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#2767 (A12): the CLI reads the two new keys with ``.get``, so a result
        that omits them prints only the plain advance line."""
        from cw.dev_queue import BODY_DRIFT_WARNING_KEY

        self._seed_review_pending(tmp_config_dir, tmp_path, signoff=False)
        monkeypatch.setattr(
            "cw.cli.dev_queue.approve.approve_ticket",
            lambda *_a, **_kw: {
                "from_stage": "review",
                "to_stage": "finalize",
                "ticket_id": "ACME-1",
                "client": "acme",
                "awaiting_signoff": False,
                "plan_requeued": False,
                "finalize_held": False,
                "plan_approved_fingerprint": None,
                "plan_promoted": False,
                BODY_DRIFT_WARNING_KEY: None,
            },
        )
        result = CliRunner().invoke(
            main, ["dev-queue", "approve", "ACME-1", "--client", "acme"]
        )
        assert result.exit_code == 0, result.output
        assert "Approved ACME-1 (acme): review -> finalize" in result.output
        assert "Review approval recorded" not in result.output

    def test_approve_plain_advance_message(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """No signoff configured: ordinary 'from -> to' advance message."""
        self._seed_review_pending(tmp_config_dir, tmp_path, signoff=False)
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "approve", "ACME-1", "--client", "acme"]
        )
        assert result.exit_code == 0, result.output
        assert "review -> finalize" in result.output
        assert "awaiting operator signoff" not in result.output

    def test_approve_signoff_awaiting_message(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Signoff configured: parked message instead of the advance arrow."""
        self._seed_review_pending(tmp_config_dir, tmp_path, signoff=True)
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "approve", "ACME-1", "--client", "acme"]
        )
        assert result.exit_code == 0, result.output
        assert "awaiting operator signoff" in result.output

    def test_approve_cli_prints_body_drift_warning_to_stderr(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#2311: an advisory body-drift warning goes to stderr; the approval
        message itself stays on stdout and the command still exits 0."""
        from cw.dev_queue import BODY_DRIFT_WARNING_KEY

        self._seed_review_pending(tmp_config_dir, tmp_path, signoff=False)
        warning = "Warning: the body of ticket ACME-1 changed (test)."
        monkeypatch.setattr(
            "cw.cli.dev_queue.approve.approve_ticket",
            lambda *_a, **_kw: {
                "from_stage": "plan",
                "to_stage": "plan",
                "ticket_id": "ACME-1",
                "client": "acme",
                "awaiting_signoff": False,
                "plan_requeued": True,
                "finalize_held": False,
                "plan_approved_fingerprint": None,
                "plan_promoted": False,
                BODY_DRIFT_WARNING_KEY: warning,
            },
        )
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "approve", "ACME-1", "--client", "acme"]
        )
        assert result.exit_code == 0, result.output
        assert warning in result.stderr
        assert warning not in result.stdout
        assert "re-queued at plan stage" in result.stdout

    _SCOPE_DRIFT_HEAD = "0123456789abcdef0123456789abcdef01234567"

    def _seed_scope_drift(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        blocked_reason: str = "plan_scope_drift",
        review_feedback: ReviewFeedback | None = None,
    ) -> list[tuple[object, dict[str, object]]]:
        """Park ACME-1 at IMPL for *blocked_reason*; stub gh; capture events."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus

        self._seed_client(tmp_config_dir, tmp_path)
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="ACME-1",
                        client="acme",
                        stage=Stage.IMPL,
                        status=QueueItemStatus.BLOCKED_ON_USER,
                        session_id="sess-scope-drift",
                        blocked_reason=blocked_reason,
                        review_feedback=review_feedback,
                    )
                ]
            )
        )
        monkeypatch.setattr(
            "cw.dev_queue.scope_drift.branch_head_sha_on_origin",
            lambda *_a, **_kw: (self._SCOPE_DRIFT_HEAD, True),
        )
        events: list[tuple[object, dict[str, object]]] = []
        monkeypatch.setattr(
            "cw.dev_queue.scope_drift.record_event",
            lambda event_type, payload, **_kw: events.append((event_type, payload)),
        )
        return events

    def test_approve_scope_drift_echoes_dropped_review_feedback(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#3637: stale feedback is dropped, named on the CLI, and on the event."""
        from cw.dev_queue import load_dev_queue
        from cw.models import OrchestratorEventType

        events = self._seed_scope_drift(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            review_feedback=make_repair_feedback(reviewed_sha="b" * 40),
        )
        result = CliRunner().invoke(
            main,
            [
                "dev-queue",
                "approve",
                "ACME-1",
                "--client",
                "acme",
                "--scope-drift",
                "a.py",
            ],
        )

        assert result.exit_code == 0, result.output
        assert "Dropped stale review feedback pinned to bbbbbbbbbbbb" in result.output
        assert "requeue" in result.output
        assert "--review-feedback-file" in result.output
        event_type, payload = events[0]
        assert event_type == OrchestratorEventType.TICKET_APPROVED
        assert payload["dropped_review_feedback_sha"] == "b" * 40
        assert load_dev_queue().tasks[0].review_feedback is None

    def test_approve_scope_drift_keeps_current_head_feedback_silently(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Feedback naming the current head is kept and not echoed as dropped."""
        from cw.dev_queue import load_dev_queue

        feedback = make_repair_feedback(reviewed_sha=self._SCOPE_DRIFT_HEAD)
        events = self._seed_scope_drift(
            tmp_config_dir, tmp_path, monkeypatch, review_feedback=feedback
        )
        result = CliRunner().invoke(
            main,
            [
                "dev-queue",
                "approve",
                "ACME-1",
                "--client",
                "acme",
                "--scope-drift",
                "a.py",
            ],
        )

        assert result.exit_code == 0, result.output
        assert "Dropped stale review feedback" not in result.output
        assert "dropped_review_feedback_sha" not in events[0][1]
        assert load_dev_queue().tasks[0].review_feedback == feedback

    def test_approve_scope_drift_happy_path(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--scope-drift stamps the approval, re-queues IMPL, and records the
        grant on the TICKET_APPROVED event."""
        from cw.dev_queue import load_dev_queue
        from cw.models import OrchestratorEventType, QueueItemStatus

        events = self._seed_scope_drift(tmp_config_dir, tmp_path, monkeypatch)
        resolved_in: list[object] = []

        def _slug(git_dir: object) -> str:
            resolved_in.append(git_dir)
            return "acme/widgets"

        monkeypatch.setattr("cw.cli.dev_queue.approve._resolve_repo_slug", _slug)
        result = CliRunner().invoke(
            main,
            [
                "dev-queue",
                "approve",
                "ACME-1",
                "--client",
                "acme",
                "--scope-drift",
                " b.py, a.py,,a.py ",
            ],
        )

        assert result.exit_code == 0, result.output
        assert "impl -> impl" in result.output
        assert "a.py, b.py" in result.output
        assert self._SCOPE_DRIFT_HEAD[:12] in result.output
        assert len(events) == 1
        event_type, payload = events[0]
        assert event_type == OrchestratorEventType.TICKET_APPROVED
        grant = payload.pop("scope_grant")
        assert payload == {
            "ticket_id": "ACME-1",
            "client": "acme",
            "from_stage": "impl",
            "to_stage": "impl",
            "scope_drift_approved_extra_files": ["a.py", "b.py"],
            "scope_drift_approved_head": self._SCOPE_DRIFT_HEAD,
        }
        # #3772: the durable grant rides the same event; its exact-path list
        # and head are the approval's, and the CLI binds it to the slug it
        # resolved from the client's git dir.
        assert isinstance(grant, dict)
        assert grant["paths"] == ["a.py", "b.py"]
        assert grant["head"] == self._SCOPE_DRIFT_HEAD
        assert grant["repo"] == "acme/widgets"
        assert len(resolved_in) == 1
        assert load_dev_queue().tasks[0].scope_grants[0].repo == "acme/widgets"
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.scope_drift_approved_extra_files == ["a.py", "b.py"]
        assert task.scope_drift_approved_head == self._SCOPE_DRIFT_HEAD

    def test_approve_scope_drift_records_an_unbound_grant_when_slug_unresolvable(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No origin slug: the approval lands as a grant the carry will not reuse."""
        from cw.dev_queue import load_dev_queue

        self._seed_scope_drift(tmp_config_dir, tmp_path, monkeypatch)
        monkeypatch.setattr(
            "cw.cli.dev_queue.approve._resolve_repo_slug", lambda _git_dir: None
        )
        result = CliRunner().invoke(
            main,
            [
                "dev-queue",
                "approve",
                "ACME-1",
                "--client",
                "acme",
                "--scope-drift",
                "a.py",
            ],
        )

        assert result.exit_code == 0, result.output
        assert load_dev_queue().tasks[0].scope_grants[0].repo is None

    def test_approve_scope_drift_and_post_marker_mutually_exclusive(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events = self._seed_scope_drift(tmp_config_dir, tmp_path, monkeypatch)
        result = CliRunner().invoke(
            main,
            [
                "dev-queue",
                "approve",
                "ACME-1",
                "--client",
                "acme",
                "--scope-drift",
                "a.py",
                "--post-marker",
            ],
        )

        assert result.exit_code == 2
        assert "mutually exclusive" in result.output
        assert events == []

    def test_approve_scope_drift_wrong_blocked_reason_errors_cleanly(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import load_dev_queue
        from cw.models import QueueItemStatus

        events = self._seed_scope_drift(
            tmp_config_dir, tmp_path, monkeypatch, blocked_reason="impl_failed"
        )
        result = CliRunner().invoke(
            main,
            [
                "dev-queue",
                "approve",
                "ACME-1",
                "--client",
                "acme",
                "--scope-drift",
                "a.py",
            ],
        )

        assert result.exit_code != 0
        assert "blocked_reason is 'impl_failed'" in result.output
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert events == []
        assert load_dev_queue().tasks[0].status == QueueItemStatus.BLOCKED_ON_USER

    def test_approve_scope_drift_empty_value_errors_cleanly(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import load_dev_queue
        from cw.models import QueueItemStatus

        events = self._seed_scope_drift(tmp_config_dir, tmp_path, monkeypatch)
        result = CliRunner().invoke(
            main,
            [
                "dev-queue",
                "approve",
                "ACME-1",
                "--client",
                "acme",
                "--scope-drift",
                " , ",
            ],
        )

        assert result.exit_code != 0
        assert "no extra files" in result.output
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert events == []
        assert load_dev_queue().tasks[0].status == QueueItemStatus.BLOCKED_ON_USER

    _MUST_FIX_SHA = "fedcba9876543210fedcba9876543210fedcba98"

    _OVERRIDE_MUST_FIX_HELP = (
        "Ship past a codex MUST_FIX park (#2205) or a"
        " review_confirm_must_fix park (#3042, the confirm round after a"
        " repo review engine pass; its saved round verdict is the one"
        " overridden): records a durable"
        " operator override on the ticket, bound to the reviewed commit"
        " and the exact MUST_FIX findings on that verdict. The override"
        " is recorded, audited (actor, reason, reviewed SHA, finding"
        " identities), and does not itself advance the stage -- run"
        " `cw dev-queue requeue --stage finalize` afterward. A later"
        " review round or a moved HEAD invalidates it; FINALIZE"
        " re-checks both before shipping. Requires --reason. Mutually"
        " exclusive with --post-marker and --scope-drift."
    )

    _REASON_HELP = (
        "Operator justification for --override-must-fix, recorded"
        " verbatim on the override record and rendered into the PR"
        " body's Operator override section. Required when"
        " --override-must-fix is passed; ignored otherwise."
    )

    def _seed_must_fix(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        blocked_reason: str = "codex_must_fix_findings",
    ) -> list[tuple[object, dict[str, object]]]:
        """Park ACME-1 at REVIEW for *blocked_reason* with a blocking verdict."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus
        from tests._shared.review_builders import (
            _make_finding,
            write_review_verdict_envelope,
        )

        self._seed_client(tmp_config_dir, tmp_path)
        worktree = tmp_path / "wt-acme-1"
        worktree.mkdir()
        write_review_verdict_envelope(
            worktree,
            ticket_id="ACME-1",
            reviewed_sha=self._MUST_FIX_SHA,
            must_fix=[_make_finding(file="src/a.py", summary="Bug here")],
        )
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="ACME-1",
                        client="acme",
                        stage=Stage.REVIEW,
                        status=QueueItemStatus.BLOCKED_ON_USER,
                        session_id="sess-must-fix",
                        blocked_reason=blocked_reason,
                        worktree_path=worktree,
                    )
                ]
            )
        )
        monkeypatch.setattr("cw.operator_identity.cached_gh_login", lambda: "octocat")
        events: list[tuple[object, dict[str, object]]] = []
        monkeypatch.setattr(
            "cw.dev_queue.must_fix_override.record_event",
            lambda event_type, payload, **_kw: events.append((event_type, payload)),
        )
        return events

    def test_approve_override_must_fix_happy_path(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--override-must-fix stamps the override, leaves the row parked, and
        tells the operator the requeue step that ships it."""
        from cw.dev_queue import load_dev_queue
        from cw.models import OrchestratorEventType, QueueItemStatus

        events = self._seed_must_fix(tmp_config_dir, tmp_path, monkeypatch)
        result = CliRunner().invoke(
            main,
            [
                "dev-queue",
                "approve",
                "ACME-1",
                "--client",
                "acme",
                "--override-must-fix",
                "--reason",
                "known false positive; follow-up #77",
            ],
        )

        assert result.exit_code == 0, result.output
        assert "Recorded MUST_FIX override for ACME-1 (acme)" in result.output
        assert "1 finding" in result.output
        assert self._MUST_FIX_SHA[:12] in result.output
        assert "octocat" in result.output
        assert (
            "cw dev-queue requeue ACME-1 --client acme --stage finalize"
            in result.output
        )
        assert "records a review approval bound to that commit" in result.output
        assert len(events) == 1
        assert events[0][0] == OrchestratorEventType.TICKET_APPROVED
        assert events[0][1]["reason"] == "known false positive; follow-up #77"
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.stage == Stage.REVIEW
        assert task.must_fix_override is not None
        assert task.must_fix_override.finding_ids == [("src/a.py", "bug here")]
        assert "convergence ledger" not in result.output

    def test_approve_override_must_fix_names_a_converged_ledger(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#2834: when the override converged the clean-mode ledger past a
        dirty Claude confirm round, the echo says so in one more sentence."""
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.dev_queue.must_fix_override import MustFixOverrideApproval

        self._seed_must_fix(tmp_config_dir, tmp_path, monkeypatch)

        def _converging(
            ticket_id: str, client: str, reason: str, *, bounded: bool = False
        ) -> MustFixOverrideApproval:
            result = approve_must_fix_override_ticket(
                ticket_id, client, reason, bounded=bounded
            )
            result["ledger_overridden_round"] = 3
            return result

        monkeypatch.setattr(
            "cw.cli.dev_queue.approve.approve_must_fix_override_ticket", _converging
        )
        result = CliRunner().invoke(
            main,
            [
                "dev-queue",
                "approve",
                "ACME-1",
                "--client",
                "acme",
                "--override-must-fix",
                "--reason",
                "accepted risk",
            ],
        )

        assert result.exit_code == 0, result.output
        assert "Recorded MUST_FIX override for ACME-1 (acme)" in result.output
        assert (
            "The override also converged the clean-mode convergence ledger past"
            " Claude confirm round 3" in result.output
        )
        assert "cw review converge history-comment" in result.output

    def test_approve_override_must_fix_requires_reason(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import load_dev_queue

        events = self._seed_must_fix(tmp_config_dir, tmp_path, monkeypatch)
        result = CliRunner().invoke(
            main,
            [
                "dev-queue",
                "approve",
                "ACME-1",
                "--client",
                "acme",
                "--override-must-fix",
            ],
        )

        assert result.exit_code == 2
        assert "--override-must-fix requires --reason" in result.output
        assert events == []
        assert load_dev_queue().tasks[0].must_fix_override is None

    @pytest.mark.parametrize(
        "extra",
        [["--post-marker"], ["--scope-drift", "a.py"]],
        ids=["post_marker", "scope_drift"],
    )
    def test_approve_override_must_fix_mutually_exclusive(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        extra: list[str],
    ) -> None:
        events = self._seed_must_fix(tmp_config_dir, tmp_path, monkeypatch)
        result = CliRunner().invoke(
            main,
            [
                "dev-queue",
                "approve",
                "ACME-1",
                "--client",
                "acme",
                "--override-must-fix",
                "--reason",
                "why",
                *extra,
            ],
        )

        assert result.exit_code == 2
        assert "mutually exclusive" in result.output
        assert events == []

    def test_approve_override_must_fix_gate_error_surfaces_cleanly(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import load_dev_queue

        events = self._seed_must_fix(
            tmp_config_dir, tmp_path, monkeypatch, blocked_reason="impl_failed"
        )
        result = CliRunner().invoke(
            main,
            [
                "dev-queue",
                "approve",
                "ACME-1",
                "--client",
                "acme",
                "--override-must-fix",
                "--reason",
                "why",
            ],
        )

        assert result.exit_code != 0
        assert "blocked_reason is 'impl_failed'" in result.output
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert events == []
        assert load_dev_queue().tasks[0].must_fix_override is None

    @pytest.mark.parametrize(
        ("param_name", "expected_attr"),
        [
            ("override_must_fix", "_OVERRIDE_MUST_FIX_HELP"),
            ("override_reason", "_REASON_HELP"),
        ],
    )
    def test_approve_override_must_fix_help_text_is_pinned(
        self, param_name: str, expected_attr: str
    ) -> None:
        """The literal help text states the binding and audit properties --
        read off the option object, since `--help` rewraps it."""
        from click import Option

        from cw.cli.dev_queue.approve import dev_queue_approve

        option = next(
            param
            for param in dev_queue_approve.params
            if isinstance(param, Option) and param.name == param_name
        )
        assert option.help == getattr(self, expected_attr)

    def _seed_client(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        write_clients_yaml(ClientSpec("acme", tmp_path / "ws"), ensure_workspaces=True)

    def test_revoke_plan_approval_cli_clears_durable_approval(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A ticket with a durable plan approval has it cleared, with the
        'cleared' confirmation message (#2376)."""
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus

        self._seed_client(tmp_config_dir, tmp_path)
        task = TicketTask(
            ticket_id="ACME-1",
            client="acme",
            stage=Stage.PLAN,
            status=QueueItemStatus.BLOCKED_ON_USER,
            plan_approved_at=datetime(2026, 9, 25, tzinfo=UTC),
            plan_approved_fingerprint="a" * 64,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = CliRunner().invoke(
            main,
            ["dev-queue", "revoke-plan-approval", "ACME-1", "--client", "acme"],
        )

        assert result.exit_code == 0, result.output
        assert "Revoked plan approval for ACME-1 (acme)" in result.output
        assert "plan_approved_at and plan_approved_fingerprint cleared" in result.output
        cleared = load_dev_queue().tasks[0]
        assert cleared.plan_approved_at is None
        assert cleared.plan_approved_fingerprint is None

    def test_revoke_plan_approval_cli_no_op_when_absent(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A ticket with no durable plan approval reports the no-op message
        instead of a false 'Revoked' claim (#2376)."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus

        self._seed_client(tmp_config_dir, tmp_path)
        task = TicketTask(
            ticket_id="ACME-1",
            client="acme",
            stage=Stage.PLAN,
            status=QueueItemStatus.BLOCKED_ON_USER,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = CliRunner().invoke(
            main,
            ["dev-queue", "revoke-plan-approval", "ACME-1", "--client", "acme"],
        )

        assert result.exit_code == 0, result.output
        assert "No durable plan approval to revoke for ACME-1 (acme)" in result.output


class TestPlanMarkerHelpers:
    """Pure-function tests for ``cw.cli.dev_queue._plan_marker`` (#2194)."""

    def test_bare_marker_is_not_substring_of_bound_marker(self) -> None:
        """Neither form contains the other, so a body check for one never
        matches the other -- pin that both ways."""
        from cw.cli.dev_queue._plan_marker import (
            _PLAN_APPROVED_MARKER,
            _plan_approved_marker,
        )

        bound = _plan_approved_marker("a" * 64)
        assert _PLAN_APPROVED_MARKER not in bound
        assert bound not in _PLAN_APPROVED_MARKER

    def test_plan_approved_marker_none_returns_bare(self) -> None:
        """No recorded fingerprint: the pre-#2194 bare marker, unchanged."""
        from cw.cli.dev_queue._plan_marker import (
            _PLAN_APPROVED_MARKER,
            _plan_approved_marker,
        )

        assert _plan_approved_marker(None) == _PLAN_APPROVED_MARKER

    def test_plan_approved_marker_valid_fingerprint_embeds(self) -> None:
        """The bound form is the documented `<!-- ...: <sha> -->` string."""
        from cw.cli.dev_queue._plan_marker import _plan_approved_marker

        fingerprint = "0" * 63 + "f"
        assert (
            _plan_approved_marker(fingerprint)
            == f"<!-- auto-dev-plan-approved: {fingerprint} -->"
        )

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "a" * 63,
            "a" * 65,
            "A" * 64,
            "g" * 64,
            "a" * 64 + "\n",
            "a" * 61 + " -->",
            "x --> <!-- evil",
        ],
    )
    def test_plan_approved_marker_malformed_returns_bare(self, value: str) -> None:
        """Anything but a 64-character lowercase hex digest falls back to the
        bare marker -- notably a trailing newline (why `fullmatch`, not
        `^...$`) and anything that could break out of the HTML comment."""
        from cw.cli.dev_queue._plan_marker import (
            _PLAN_APPROVED_MARKER,
            _plan_approved_marker,
        )

        assert _plan_approved_marker(value) == _PLAN_APPROVED_MARKER

    def test_is_plan_draft_fingerprint_accepts_hashlib_sha256_hexdigest(self) -> None:
        """The validator's contract is stdlib SHA-256 hex output, which is
        what the *Plan-draft fingerprint rule* produces."""
        import hashlib

        from cw.cli.dev_queue._plan_marker import _is_plan_draft_fingerprint

        assert _is_plan_draft_fingerprint(hashlib.sha256(b"x").hexdigest())


# ---------------------------------------------------------------------------
# TestDevQueueWaitSentinelAware (GitHub issue #535)
# ---------------------------------------------------------------------------


class TestDevQueueWaitSentinelAware:
    """Sentinel-aware ``cw dev-queue wait`` (GitHub issue #535).

    Tests for the inline poll loop that reads AUTO_DEV_RESULT sentinels
    from the transcript directly instead of relying solely on task-status
    polling.  Exercises TERMINAL, HEARTBEAT→TERMINAL, ATTENTION, and the
    spawn-window (session_id=None) grace path.
    """

    # --- shared sentinel text fixtures ---

    _SHIPPED_SENTINEL = (
        "<<<AUTO_DEV_RESULT\n"
        "{\n"
        '  "schema_version": 2,\n'
        '  "ticket_id": "535",\n'
        '  "status": "shipped",\n'
        '  "stage_reached": "stage5_post_create",\n'
        '  "scope": {"tier": "small", "files": 2, "lines_estimate": 30,\n'
        '    "lines_actual": 25, "forbidden_touched": false},\n'
        '  "plan_source": "linear_existing",\n'
        '  "branch": "dev/535-fix",\n'
        '  "worktree_path": null,\n'
        '  "fork_point_sha": "abc535",\n'
        '  "commits": ["def535"],\n'
        '  "pr": {"number": 535, '
        '"url": "https://github.com/foo/bar/pull/535", '
        '"auto_merge": true, "base": "main"},\n'
        '  "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},\n'
        '  "health": {"lowest_agent_confidence": "HIGH",'
        ' "any_incomplete_risk": false,\n'
        '    "shortcuts": [], "recommendation": "PROCEED",\n'
        '    "downgrade_applied": false,'
        ' "fix_loop_escalated": false},\n'
        '  "friction_highlights": [],\n'
        '  "blocker": null,\n'
        '  "next_actions": []\n'
        "}\n"
        "AUTO_DEV_RESULT>>>"
    )

    def _seed_running_task(
        self,
        ticket_id: str,
        session_id: str | None,
        client: str = "genhealth",
    ) -> None:
        """Write a RUNNING TicketTask to the dev queue."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=ticket_id,
                    client=client,
                    status=QueueItemStatus.RUNNING,
                    session_id=session_id,
                )
            ]
        )
        save_dev_queue(store)

    def _make_running_session(
        self,
        session_id: str,
        worktree: Path,
        claude_session_id: str | None = None,
        surface_ref: str = "abcd1234",
        started_at: datetime | None = None,
        reap_proposed_at: datetime | None = None,
        last_result: dict[str, object] | None = None,
        last_result_source: LastResultSource | None = None,
    ) -> Session:
        """Build an ACTIVE Session pointing at *worktree*."""
        return _make_daemon_session(
            id=session_id,
            name="genhealth/impl",
            client="genhealth",
            workspace_path=worktree,
            worktree_path=worktree,
            surface_ref=surface_ref,
            claude_session_id=claude_session_id,
            started_at=started_at or datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
            reap_proposed_at=reap_proposed_at,
            last_result=last_result,
            last_result_source=last_result_source,
        )

    def test_terminal_shipped_csid_set(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """TERMINAL: transcript has ``shipped`` sentinel, csid known → exit 0."""
        import json as _json

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        monkeypatch.setattr("cw._util.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-535"
        worktree.mkdir(parents=True)

        session_id = "sess535a"
        csid = "uuid-535a-csid-set-1234"
        _write_stop_hook_transcript(fake_home, worktree, csid, self._SHIPPED_SENTINEL)
        self._seed_running_task("GEN-535", session_id)

        from cw.auto_dev_result import parse_stdout

        session = self._make_running_session(
            session_id,
            worktree,
            claude_session_id=csid,
            last_result=parse_stdout(self._SHIPPED_SENTINEL).model_dump(mode="json"),
            last_result_source=LastResultSource.STOP_HOOK_HARVEST,
        )
        state = CwState(sessions=[session])
        from cw.config import save_state as _save_state

        _save_state(state)

        # No real sleep/monotonic needed — sentinel found on first poll.
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.monotonic", lambda: 0.0)

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-535", "--client", "genhealth", "--json"],
        )
        assert result.exit_code == 0, result.output
        payload = _json.loads(result.output.strip())
        assert payload["state"] == "terminal"
        assert payload["sentinel_status"] == "shipped"
        assert payload["pr_url"] == "https://github.com/foo/bar/pull/535"
        assert payload["ticket_id"] == "GEN-535"

    def test_terminal_merge_pending_exits_blocked_not_failed(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A ``merge_pending`` sentinel exits 2 (blocked family), not 1.

        Dispatch routes a merge_pending sentinel's task to BLOCKED_ON_USER
        (#899), so the sentinel-aware path must agree with the queue-status
        path. Before the _WAIT_STATUS_EXIT drift fix, merge_pending was
        missing from the map and fell through .get()'s FAILED default.
        """
        import json as _json

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        monkeypatch.setattr("cw._util.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-mp"
        worktree.mkdir(parents=True)

        session_id = "sessmp1"
        csid = "uuid-mp-csid-set-1234"
        sentinel_text = self._SHIPPED_SENTINEL.replace(
            '"status": "shipped"', '"status": "merge_pending"'
        )
        _write_stop_hook_transcript(fake_home, worktree, csid, sentinel_text)
        self._seed_running_task("GEN-899", session_id)

        from cw.auto_dev_result import parse_stdout

        session = self._make_running_session(
            session_id,
            worktree,
            claude_session_id=csid,
            last_result=parse_stdout(sentinel_text).model_dump(mode="json"),
            last_result_source=LastResultSource.STOP_HOOK_HARVEST,
        )
        from cw.config import save_state as _save_state

        _save_state(CwState(sessions=[session]))

        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.monotonic", lambda: 0.0)

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-899", "--client", "genhealth", "--json"],
        )
        assert result.exit_code == 2, result.output
        payload = _json.loads(result.output.strip())
        assert payload["state"] == "terminal"
        assert payload["sentinel_status"] == "merge_pending"

    def test_stage_complete_sentinel_keeps_polling(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A ``stage_complete`` sentinel is not terminal — the wait keeps polling.

        stage_complete is a successful intermediate hand-off (the ticket
        advances to its next stage), so the loop must poll on toward the
        ticket's real terminal state instead of exiting FAILED. With no
        further transition the wait runs to its hard ceiling (exit 124) —
        which proves the sentinel was not treated as terminal.
        """
        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        monkeypatch.setattr("cw._util.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-sc"
        worktree.mkdir(parents=True)

        session_id = "sesssc1"
        csid = "uuid-sc-csid-set-1234"
        sentinel_text = (
            self._SHIPPED_SENTINEL.replace(
                '"status": "shipped"', '"status": "stage_complete"'
            )
            .replace(
                '"stage_reached": "stage5_post_create"',
                '"stage_reached": "stage2_impl"',
            )
            .replace(
                '"pr": {"number": 535, '
                '"url": "https://github.com/foo/bar/pull/535", '
                '"auto_merge": true, "base": "main"}',
                '"pr": null',
            )
        )
        _write_stop_hook_transcript(fake_home, worktree, csid, sentinel_text)
        self._seed_running_task("GEN-699", session_id)

        # Non-native surface_ref keeps Step 5's roster probe out of play.
        session = self._make_running_session(
            session_id, worktree, claude_session_id=csid, surface_ref="win-1"
        )
        from cw.config import save_state as _save_state

        _save_state(CwState(sessions=[session]))

        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        # First monotonic() sets the deadline; the next poll's deadline check
        # is already past it, so a non-terminal first pass exits 124.
        clock = iter([0.0, 100000.0, 200000.0])
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.monotonic", lambda: next(clock))

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-699", "--client", "genhealth"],
        )
        assert result.exit_code == 124, result.output
        assert "FAILED" not in result.output

    def test_wait_status_exit_covers_status_vocabulary(self) -> None:
        """Drift guard: _WAIT_STATUS_EXIT tracks the schema Status vocabulary.

        Every Status value must either have an explicit exit-code mapping, be
        an intermediate advance status (handled by continuing to poll), or be
        a dispatch hand-off status (waited out until dispatch routes it, #2693).
        A new Status value fails here until it is classified — preventing the
        silent fall-through-to-FAILED drift this table had for
        stage_complete/merge_pending (#1535 drift class).
        """
        from typing import get_args

        from cw.auto_dev_result import INTERMEDIATE_ADVANCE_STATUSES, Status
        from cw.cli.dev_queue.wait import _WAIT_HANDOFF_STATUSES, _WAIT_STATUS_EXIT

        vocabulary = set(get_args(Status))
        classified = (
            set(_WAIT_STATUS_EXIT)
            | set(INTERMEDIATE_ADVANCE_STATUSES)
            | set(_WAIT_HANDOFF_STATUSES)
        )
        assert classified == vocabulary
        assert not set(_WAIT_STATUS_EXIT) & set(INTERMEDIATE_ADVANCE_STATUSES)
        assert not set(_WAIT_STATUS_EXIT) & set(_WAIT_HANDOFF_STATUSES)

    def test_terminal_shipped_csid_none_resolved_via_glob(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """TERMINAL detection via ``session.last_result`` is independent of
        transcript presence and csid resolution.

        Step 2a runs before Step 3 (csid resolution), so a populated
        ``session.last_result`` short-circuits the terminal decision without
        needing a resolvable ``claude_session_id`` or an existing transcript
        at all -- ``claude_session_id`` stays ``None`` and no transcript file
        is written. ``_csid_from_transcript``'s glob-resolution mechanism
        this test previously exercised keeps direct, independent unit
        coverage at ``tests/test_reconcile_shared_sentinels.py``'s
        ``test_csid_from_transcript_via_helper``.
        """
        import json as _json

        from cw.auto_dev_result import parse_stdout

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        monkeypatch.setattr("cw._util.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-535b"
        worktree.mkdir(parents=True)

        session_id = "sess535b"

        self._seed_running_task("GEN-535B", session_id)

        started = datetime(2024, 1, 1, 0, 0, 0, tzinfo=UTC)
        session = self._make_running_session(
            session_id,
            worktree,
            claude_session_id=None,
            started_at=started,
            last_result=parse_stdout(self._SHIPPED_SENTINEL).model_dump(mode="json"),
            last_result_source=LastResultSource.STOP_HOOK_HARVEST,
        )
        state = CwState(sessions=[session])
        from cw.config import save_state as _save_state

        _save_state(state)

        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        # Advancing (not frozen) clock: Step 2a short-circuits on the very
        # first iteration post-fix regardless of clock shape, but pre-fix
        # there is no transcript/csid for the old branch to find a sentinel
        # in, so a frozen clock would spin forever instead of hitting the
        # deadline -- this bounded clock keeps a pre-fix run fast (exit 124)
        # rather than hanging.
        clock = iter([0.0, 100000.0])
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.time.monotonic", lambda: next(clock, 100000.0)
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-535B", "--client", "genhealth", "--json"],
        )
        assert result.exit_code == 0, result.output
        payload = _json.loads(result.output.strip())
        assert payload["state"] == "terminal"
        assert payload["sentinel_status"] == "shipped"

    def test_heartbeat_then_terminal(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """HEARTBEAT → TERMINAL: first poll no sentinel, second poll shipped."""
        import json as _json

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        monkeypatch.setattr("cw._util.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-535c"
        worktree.mkdir(parents=True)

        session_id = "sess535c"
        csid = "uuid-535c"
        self._seed_running_task("GEN-535C", session_id)

        started = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        session = self._make_running_session(
            session_id, worktree, claude_session_id=csid, started_at=started
        )
        state = CwState(sessions=[session])
        from cw.config import save_state as _save_state

        _save_state(state)

        # First call: transcript exists (fresh, no sentinel) → keep polling.
        # Second call: transcript has shipped sentinel → TERMINAL.
        encoded = str(worktree).replace("/", "-").replace(".", "-")
        project_dir = fake_home / ".claude" / "projects" / encoded
        project_dir.mkdir(parents=True, exist_ok=True)
        transcript = project_dir / f"{csid}.jsonl"

        call_count = [0]

        def _fake_sentinel(
            cwd: str, claude_session_id: str | None, **_kwargs: object
        ) -> object:
            """Return None on first call, AutoDevResult on second.

            The second call also mutates session.last_result -- Step 2a
            (the fix for #2397) reads that at the TOP of every poll, so this
            mutation only becomes visible starting at the loop's THIRD
            iteration, not the second. The transcript-parsed return value
            here now only feeds the heartbeat/BlockedResult-guard path.
            """
            from cw.auto_dev_result import parse_stdout

            call_count[0] += 1
            if call_count[0] == 1:
                # Write a fresh-mtime transcript (no sentinel) to prevent ATTENTION.
                transcript.write_text(json.dumps({"type": "user"}) + "\n")
                return None
            # Second poll: inject the shipped sentinel into the transcript
            # AND stamp session.last_result (visible starting next poll).
            transcript.write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "content": [
                                {"type": "text", "text": self._SHIPPED_SENTINEL}
                            ]
                        },
                    }
                )
                + "\n"
            )
            from cw.config import load_state as _load_state
            from cw.config import save_state as _save_state_inner

            fresh_state = _load_state()
            for fresh_session in fresh_state.sessions:
                if fresh_session.id == session_id:
                    fresh_session.last_result = parse_stdout(
                        self._SHIPPED_SENTINEL
                    ).model_dump(mode="json")
                    fresh_session.last_result_source = (
                        LastResultSource.STOP_HOOK_HARVEST
                    )
            _save_state_inner(fresh_state)
            return parse_stdout(self._SHIPPED_SENTINEL)

        monkeypatch.setattr(
            "cw.cli.dev_queue.wait._parse_sentinel_from_transcript", _fake_sentinel
        )
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)

        # monotonic: first poll returns 0.0 (under the default 21600s deadline).
        # After first sleep, return 10.0 (still under deadline).
        monotonic_values = iter([0.0, 0.0, 10.0, 10.0])
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.time.monotonic", lambda: next(monotonic_values, 10.0)
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-535C", "--client", "genhealth", "--json"],
        )
        assert result.exit_code == 0, result.output
        payload = _json.loads(result.output.strip())
        assert payload["state"] == "terminal"
        assert payload["sentinel_status"] == "shipped"
        assert call_count[0] == 2

    def test_dev_queue_wait_reuses_warned_blocks_set_across_polls(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """``dev_queue_wait`` creates ``warned_blocks`` once outside the poll
        loop and threads the SAME set object into every poll (issue #1247) —
        not a fresh set per iteration, which would defeat the dedup.
        """
        import json as _json

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        monkeypatch.setattr("cw._util.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-535i"
        worktree.mkdir(parents=True)

        session_id = "sess535i"
        csid = "uuid-535i"
        self._seed_running_task("GEN-535I", session_id)

        started = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        session = self._make_running_session(
            session_id, worktree, claude_session_id=csid, started_at=started
        )
        state = CwState(sessions=[session])
        from cw.config import save_state as _save_state

        _save_state(state)

        encoded = str(worktree).replace("/", "-").replace(".", "-")
        project_dir = fake_home / ".claude" / "projects" / encoded
        project_dir.mkdir(parents=True, exist_ok=True)
        transcript = project_dir / f"{csid}.jsonl"

        call_count = [0]
        seen_warned_blocks: list[object] = []

        def _fake_sentinel(
            cwd: str, claude_session_id: str | None, **kwargs: object
        ) -> object:
            """Record identity of the warned_blocks kwarg across calls.

            The second call also mutates session.last_result -- Step 2a
            reads that at the TOP of every poll, so it only becomes visible
            starting at the loop's THIRD iteration, keeping call_count[0]
            at exactly 2 (see test_heartbeat_then_terminal for the same
            shape).
            """
            from cw.auto_dev_result import parse_stdout

            seen_warned_blocks.append(kwargs.get("warned_blocks"))
            call_count[0] += 1
            if call_count[0] == 1:
                transcript.write_text(json.dumps({"type": "user"}) + "\n")
                return None
            transcript.write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "content": [
                                {"type": "text", "text": self._SHIPPED_SENTINEL}
                            ]
                        },
                    }
                )
                + "\n"
            )
            from cw.config import load_state as _load_state
            from cw.config import save_state as _save_state_inner

            fresh_state = _load_state()
            for fresh_session in fresh_state.sessions:
                if fresh_session.id == session_id:
                    fresh_session.last_result = parse_stdout(
                        self._SHIPPED_SENTINEL
                    ).model_dump(mode="json")
                    fresh_session.last_result_source = (
                        LastResultSource.STOP_HOOK_HARVEST
                    )
            _save_state_inner(fresh_state)
            return parse_stdout(self._SHIPPED_SENTINEL)

        monkeypatch.setattr(
            "cw.cli.dev_queue.wait._parse_sentinel_from_transcript", _fake_sentinel
        )
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)

        monotonic_values = iter([0.0, 0.0, 10.0, 10.0])
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.time.monotonic", lambda: next(monotonic_values, 10.0)
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-535I", "--client", "genhealth", "--json"],
        )
        assert result.exit_code == 0, result.output
        payload = _json.loads(result.output.strip())
        assert payload["state"] == "terminal"
        assert call_count[0] == 2
        assert len(seen_warned_blocks) == 2
        assert seen_warned_blocks[0] is not None
        assert seen_warned_blocks[0] is seen_warned_blocks[1]

    def test_attention_stale_not_in_roster(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """ATTENTION: stale + no sentinel + not in roster → exit 3."""
        import json as _json

        from cw.cli.dev_queue._group import _WAIT_EXIT_ATTENTION

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        monkeypatch.setattr("cw._util.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-535d"
        worktree.mkdir(parents=True)

        session_id = "sess535d"
        surface_ref = "deadbeef"  # 8-char hex
        csid = "uuid-535d"

        self._seed_running_task("GEN-535D", session_id)

        # Session started at T=0; transcript last-written at T=1 (well within history).
        # freeze_time at T=9999 makes the transcript very stale.
        started = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        session = self._make_running_session(
            session_id,
            worktree,
            claude_session_id=csid,
            surface_ref=surface_ref,
            started_at=started,
        )
        state = CwState(sessions=[session])
        from cw.config import save_state as _save_state

        _save_state(state)

        # Write a stale transcript (no sentinel).
        encoded = str(worktree).replace("/", "-").replace(".", "-")
        project_dir = fake_home / ".claude" / "projects" / encoded
        project_dir.mkdir(parents=True, exist_ok=True)
        transcript = project_dir / f"{csid}.jsonl"
        transcript.write_text(json.dumps({"type": "user"}) + "\n")

        # Freeze time at a point far in the future relative to the transcript mtime.
        # The transcript mtime will be "now" (real time), but with freeze_time the
        # datetime.now(UTC) call inside _transcript_age_seconds will return a future
        # time, making the age appear large.
        #
        # Strategy: mock _transcript_age_seconds to return a large value directly,
        # and mock _parse_sentinel_from_transcript to return None.
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait._parse_sentinel_from_transcript",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait._transcript_age_seconds",
            lambda *_a, **_kw: 99999.0,  # very stale
        )

        # Daemon roster does NOT contain surface_ref.
        from cw.native_daemon import FakeNativeDaemonClient

        fake_daemon = FakeNativeDaemonClient()
        # Don't add surface_ref to roster → not in roster.
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.get_native_daemon_client", lambda: fake_daemon
        )

        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.monotonic", lambda: 0.0)

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-535D", "--client", "genhealth", "--json"],
        )
        assert result.exit_code == _WAIT_EXIT_ATTENTION, result.output
        payload = _json.loads(result.output.strip())
        assert payload["state"] == "attention"
        assert payload["sentinel_status"] is None

    def test_spawn_window_session_id_none_no_attention(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Spawn-window: session_id=None → keeps polling, never fires ATTENTION."""
        from cw.cli.dev_queue._group import _WAIT_EXIT_TIMEOUT

        self._seed_running_task("GEN-535E", session_id=None)

        # monotonic: first poll → 0.0; second call (deadline check) → 99999.0 (expired).
        monotonic_calls = iter([0.0, 99999.0])
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.time.monotonic",
            lambda: next(monotonic_calls, 99999.0),
        )
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)

        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "wait", "GEN-535E", "--client", "genhealth"]
        )
        # Should timeout (124), NOT attention (3) — spawn-window grace.
        assert result.exit_code == _WAIT_EXIT_TIMEOUT, result.output

    def test_reaped_mid_wait_exit_attention(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Reap mid-wait: session_id transitions non-None→None → exit 3
        (#542, #1557: now requires reap_proposed_at evidence).

        First poll sees RUNNING task with session_id set (spawn-window grace
        does NOT apply — session is registered).  Between polls, reconcile
        reverts the task to PENDING and clears session_id.  The wait must
        detect the non-None→None transition, confirm it against
        ``reap_proposed_at`` on the prior session, and surface ATTENTION
        rather than riding to the --timeout ceiling.
        """
        import json as _json

        from cw.cli.dev_queue._group import _WAIT_EXIT_ATTENTION
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        ticket_id = "GEN-542"
        session_id = "sess542-reap"
        surface_ref = "abcd5420"

        # Seed a running session in state so the first poll has somewhere to look.
        worktree = tmp_path / "wt" / "auto-dev-542"
        worktree.mkdir(parents=True)
        session = self._make_running_session(
            session_id,
            worktree,
            claude_session_id="uuid-542",
            surface_ref=surface_ref,
            reap_proposed_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        from cw.config import save_state as _save_state

        _save_state(CwState(sessions=[session]))

        # load_dev_queue: first call → RUNNING+session_id; second → PENDING+None.
        call_count = [0]

        def _fake_load() -> DevQueueStore:
            call_count[0] += 1
            first = call_count[0] <= 1
            status = QueueItemStatus.RUNNING if first else QueueItemStatus.PENDING
            sid = session_id if first else None
            return DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id=ticket_id,
                        client="genhealth",
                        status=status,
                        session_id=sid,
                    )
                ]
            )

        monkeypatch.setattr("cw.cli.dev_queue.wait.load_dev_queue", _fake_load)

        # No sentinel on the first poll (transcript hasn't finished writing yet).
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait._parse_sentinel_from_transcript",
            lambda *_a, **_kw: None,
        )
        # Fresh transcript → not stale → normal ATTENTION predicate won't fire.
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait._transcript_age_seconds", lambda *_a, **_kw: 10.0
        )
        # Session in daemon roster → normal ATTENTION predicate won't fire.
        from cw.native_daemon import FakeNativeDaemonClient

        fake_daemon = FakeNativeDaemonClient()
        fake_daemon._live.add(surface_ref)
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.get_native_daemon_client", lambda: fake_daemon
        )

        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        # Monotonic call sequence:
        #   call 1 — deadline init (0.0 → deadline=21600)
        #   call 2 — first-poll deadline check (0.0 → not expired)
        #   call 3 — second-poll spawn-window deadline check (99999 → expired,
        #             only reached when the fix is NOT applied; with the fix
        #             _handle_reaped_mid_wait raises before this is needed).
        monotonic_calls = iter([0.0, 0.0, 99999.0])
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.time.monotonic",
            lambda: next(monotonic_calls, 99999.0),
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", ticket_id, "--client", "genhealth", "--json"],
        )
        assert result.exit_code == _WAIT_EXIT_ATTENTION, result.output
        payload = _json.loads(result.output.strip())
        assert payload["state"] == "attention"
        assert payload["reason"] == "reaped_awaiting_redispatch"
        assert payload["session_id"] == session_id
        assert payload["status"] == "pending"
        assert payload["elapsed_seconds"] is None
        assert payload["transcript_age_seconds"] is None

    def test_reaped_mid_wait_no_evidence_keeps_polling(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """session_id non-None→None with NO reap_proposed_at → keep polling (#1557).

        This is the normal inter-stage handoff shape: a stage boundary clears
        session_id without reconcile ever having proposed a reap.  Absent
        ``reap_proposed_at`` evidence on the prior session, the wait must NOT
        fire ATTENTION — it should fall through to spawn-window grace and
        ultimately hit the --timeout ceiling rather than raising Exit(3).
        """
        from cw.cli.dev_queue._group import _WAIT_EXIT_TIMEOUT
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        ticket_id = "GEN-1557"
        session_id = "sess1557-normal"
        surface_ref = "abcd1557"

        worktree = tmp_path / "wt" / "auto-dev-1557"
        worktree.mkdir(parents=True)
        session = self._make_running_session(
            session_id, worktree, claude_session_id="uuid-1557", surface_ref=surface_ref
        )
        from cw.config import save_state as _save_state

        _save_state(CwState(sessions=[session]))

        call_count = [0]

        def _fake_load() -> DevQueueStore:
            call_count[0] += 1
            first = call_count[0] <= 1
            status = QueueItemStatus.RUNNING if first else QueueItemStatus.PENDING
            sid = session_id if first else None
            return DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id=ticket_id,
                        client="genhealth",
                        status=status,
                        session_id=sid,
                    )
                ]
            )

        monkeypatch.setattr("cw.cli.dev_queue.wait.load_dev_queue", _fake_load)
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait._parse_sentinel_from_transcript",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait._transcript_age_seconds", lambda *_a, **_kw: 10.0
        )
        from cw.native_daemon import FakeNativeDaemonClient

        fake_daemon = FakeNativeDaemonClient()
        fake_daemon._live.add(surface_ref)
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.get_native_daemon_client", lambda: fake_daemon
        )

        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        # deadline init, first-poll check (alive), second-poll spawn-window
        # check (expired) — same shape as test_reaped_mid_wait_exit_attention,
        # but reached here because there is no reap evidence to gate on.
        monotonic_calls = iter([0.0, 0.0, 99999.0])
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.time.monotonic",
            lambda: next(monotonic_calls, 99999.0),
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", ticket_id, "--client", "genhealth", "--json"],
        )
        assert result.exit_code == _WAIT_EXIT_TIMEOUT, result.output

    def test_reaped_mid_wait_old_session_absent_keeps_polling(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """session_id non-None→None with the old session pruned from state
        entirely → keep polling (#1557).

        No ``Session`` row exists for the observed old session_id at all
        (not merely one with ``reap_proposed_at=None``).  Absence of evidence
        must fail toward the non-alarming default, same as the sibling test.
        """
        from cw.cli.dev_queue._group import _WAIT_EXIT_TIMEOUT
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        ticket_id = "GEN-1557B"
        session_id = "sess1557-absent"

        from cw.config import save_state as _save_state

        _save_state(CwState(sessions=[]))

        call_count = [0]

        def _fake_load() -> DevQueueStore:
            call_count[0] += 1
            first = call_count[0] <= 1
            status = QueueItemStatus.RUNNING if first else QueueItemStatus.PENDING
            sid = session_id if first else None
            return DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id=ticket_id,
                        client="genhealth",
                        status=status,
                        session_id=sid,
                    )
                ]
            )

        monkeypatch.setattr("cw.cli.dev_queue.wait.load_dev_queue", _fake_load)
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        # deadline init, first-poll "session not in state yet" grace check
        # (alive), second-poll spawn-window check (expired).
        monotonic_calls = iter([0.0, 0.0, 99999.0])
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.time.monotonic",
            lambda: next(monotonic_calls, 99999.0),
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", ticket_id, "--client", "genhealth", "--json"],
        )
        assert result.exit_code == _WAIT_EXIT_TIMEOUT, result.output

    def test_wait_attention_exit_code_constant(self) -> None:
        """_WAIT_EXIT_ATTENTION constant equals 3."""
        from cw.cli.dev_queue._group import _WAIT_EXIT_ATTENTION

        assert _WAIT_EXIT_ATTENTION == 3

    def test_wait_json_terminal_via_queue_status_has_new_keys(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--json COMPLETED queue status includes state/sentinel_status/pr_url."""
        import json as _json

        from cw.models import QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="GEN-536",
            client="genhealth",
            status=QueueItemStatus.COMPLETED,
            session_id="sess-536",
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.wait_for_terminal",
            lambda _ticket_id, _client, **_kw: task,
        )
        # Seed so load_dev_queue finds it on the fast-path.
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        save_dev_queue(DevQueueStore(tasks=[task]))

        # No sleep/monotonic needed — fast path fires immediately.
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.monotonic", lambda: 0.0)

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-536", "--client", "genhealth", "--json"],
        )
        assert result.exit_code == 0, result.output
        payload = _json.loads(result.output.strip())
        # Backward-compat: old keys still present.
        assert payload["ticket_id"] == "GEN-536"
        assert payload["client"] == "genhealth"
        assert payload["status"] == "completed"
        assert payload["session_id"] == "sess-536"
        # New keys present.
        assert payload["state"] == "terminal"
        assert "sentinel_status" in payload
        assert "pr_url" in payload

    def test_terminal_non_json_output(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """TERMINAL via sentinel without --json emits human-readable line."""
        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        monkeypatch.setattr("cw._util.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-535f"
        worktree.mkdir(parents=True)

        session_id = "sess535f"
        csid = "uuid-535f"
        _write_stop_hook_transcript(fake_home, worktree, csid, self._SHIPPED_SENTINEL)
        self._seed_running_task("GEN-535F", session_id)

        from cw.auto_dev_result import parse_stdout

        session = self._make_running_session(
            session_id,
            worktree,
            claude_session_id=csid,
            last_result=parse_stdout(self._SHIPPED_SENTINEL).model_dump(mode="json"),
            last_result_source=LastResultSource.STOP_HOOK_HARVEST,
        )
        from cw.config import save_state as _save_state

        _save_state(CwState(sessions=[session]))

        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.monotonic", lambda: 0.0)

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-535F", "--client", "genhealth"],
        )
        assert result.exit_code == 0, result.output
        assert "SHIPPED" in result.output

    def test_attention_non_json_output(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """ATTENTION without --json emits human-readable line."""
        from cw.cli.dev_queue._group import _WAIT_EXIT_ATTENTION

        worktree = tmp_path / "wt" / "auto-dev-535g"
        worktree.mkdir(parents=True)
        session_id = "sess535g"
        surface_ref = "cafe1234"

        self._seed_running_task("GEN-535G", session_id)
        session = self._make_running_session(
            session_id, worktree, surface_ref=surface_ref
        )
        from cw.config import save_state as _save_state

        _save_state(CwState(sessions=[session]))

        monkeypatch.setattr(
            "cw.cli.dev_queue.wait._parse_sentinel_from_transcript",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait._transcript_age_seconds", lambda *_a, **_kw: 99999.0
        )
        from cw.native_daemon import FakeNativeDaemonClient

        _fake_daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.get_native_daemon_client", lambda: _fake_daemon
        )
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.monotonic", lambda: 0.0)

        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "wait", "GEN-535G", "--client", "genhealth"]
        )
        assert result.exit_code == _WAIT_EXIT_ATTENTION
        assert "ATTENTION" in result.output

    def test_heartbeat_timeout_path(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """HEARTBEAT: transcript fresh, hard ceiling hit → exit 124."""
        from cw.cli.dev_queue._group import _WAIT_EXIT_TIMEOUT

        worktree = tmp_path / "wt" / "auto-dev-535h"
        worktree.mkdir(parents=True)
        session_id = "sess535h"
        surface_ref = "1234cafe"  # 8-char hex

        self._seed_running_task("GEN-535H", session_id)
        session = self._make_running_session(
            session_id, worktree, surface_ref=surface_ref
        )
        from cw.config import save_state as _save_state

        _save_state(CwState(sessions=[session]))

        monkeypatch.setattr(
            "cw.cli.dev_queue.wait._parse_sentinel_from_transcript",
            lambda *_a, **_kw: None,
        )
        # Fresh transcript (not stale) → no ATTENTION.
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait._transcript_age_seconds", lambda *_a, **_kw: 5.0
        )
        from cw.native_daemon import FakeNativeDaemonClient

        _fake_d = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.get_native_daemon_client", lambda: _fake_d
        )
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)

        # First monotonic() call (deadline init): 0.0.
        # Subsequent calls (deadline checks): first returns 0.0 (alive),
        # then 9999.0 (deadline exceeded after heartbeat).
        mono_values = iter([0.0, 0.0, 99999.0])
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.time.monotonic", lambda: next(mono_values, 99999.0)
        )

        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "wait", "GEN-535H", "--client", "genhealth"]
        )
        assert result.exit_code == _WAIT_EXIT_TIMEOUT, result.output

    def test_transcript_age_seconds_no_project_dir(
        self, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        """_transcript_age_seconds returns None when worktree_path is None."""
        from cw.reconcile._shared._transcripts import _transcript_age_seconds

        session = Session(
            id="test-age-1",
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=tmp_path,
            worktree_path=None,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        result = _transcript_age_seconds(session, datetime.now(UTC))
        assert result is None

    def test_transcript_age_seconds_no_transcript_file(
        self, tmp_path: Path, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_transcript_age_seconds returns None when transcript file is missing."""
        from cw.reconcile._shared._transcripts import _transcript_age_seconds

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        monkeypatch.setattr("cw._util.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "no-transcript"
        worktree.mkdir(parents=True)

        session = Session(
            id="test-age-2",
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=worktree,
            worktree_path=worktree,
            claude_session_id="missing-csid",
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        # project_dir will exist (fake_home/.claude/projects/...) but transcript won't.
        encoded = str(worktree).replace("/", "-").replace(".", "-")
        project_dir = fake_home / ".claude" / "projects" / encoded
        project_dir.mkdir(parents=True, exist_ok=True)

        result = _transcript_age_seconds(session, datetime.now(UTC))
        assert result is None

    def test_transcript_age_seconds_no_csid_no_candidates(
        self, tmp_path: Path, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_transcript_age_seconds with no csid and no .jsonl files returns None."""
        from cw.reconcile._shared._transcripts import _transcript_age_seconds

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        monkeypatch.setattr("cw._util.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "no-candidates"
        worktree.mkdir(parents=True)
        encoded = str(worktree).replace("/", "-").replace(".", "-")
        project_dir = fake_home / ".claude" / "projects" / encoded
        project_dir.mkdir(parents=True, exist_ok=True)

        session = Session(
            id="test-age-3",
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=worktree,
            worktree_path=worktree,
            claude_session_id=None,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        result = _transcript_age_seconds(session, datetime.now(UTC))
        assert result is None

    def test_transcript_age_seconds_stale_mtime_guard(
        self, tmp_path: Path, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_transcript_age_seconds returns None when transcript mtime <= started_at."""
        from cw.reconcile._shared._transcripts import _transcript_age_seconds

        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        monkeypatch.setattr("cw._util.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "stale-mtime"
        worktree.mkdir(parents=True)
        encoded = str(worktree).replace("/", "-").replace(".", "-")
        project_dir = fake_home / ".claude" / "projects" / encoded
        project_dir.mkdir(parents=True, exist_ok=True)

        # Write a .jsonl file then set its mtime to BEFORE started_at.
        transcript = project_dir / "someid.jsonl"
        transcript.write_text("{}\n")
        import os

        # started_at = 2026-06-11T12:00:00 UTC; set mtime to 2026-01-01 (before).
        os.utime(transcript, (1735689600.0, 1735689600.0))

        started = datetime(2026, 6, 11, 12, 0, 0, tzinfo=UTC)
        session = Session(
            id="test-age-4",
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=worktree,
            worktree_path=worktree,
            claude_session_id=None,
            started_at=started,
        )
        result = _transcript_age_seconds(session, datetime.now(UTC))
        assert result is None

    def test_transcript_age_seconds_oserror_returns_none(
        self, tmp_path: Path, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_transcript_age_seconds returns None when stat() raises OSError."""
        from cw.reconcile._shared._transcripts import _transcript_age_seconds

        worktree = tmp_path / "wt" / "oserr"
        worktree.mkdir(parents=True)

        session = Session(
            id="test-age-5",
            name="c/impl",
            client="c",
            purpose=SessionPurpose.IMPL,
            workspace_path=worktree,
            worktree_path=worktree,
            claude_session_id="fake-csid",
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

        fake_path = worktree / "fake.jsonl"
        monkeypatch.setattr(
            "cw.reconcile._shared._transcripts._locate_session_transcript",
            lambda *_a, **_kw: fake_path,
        )

        result = _transcript_age_seconds(session, datetime.now(UTC))
        assert result is None

    def test_spawn_window_session_not_in_state_polls_then_times_out(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """session_id set but session not in CwState → poll, eventually timeout."""
        from cw.cli.dev_queue._group import _WAIT_EXIT_TIMEOUT

        self._seed_running_task("GEN-535I", session_id="orphan-sess")
        # State has no sessions — session not found.
        from cw.config import save_state as _save_state

        _save_state(CwState(sessions=[]))

        # First call for deadline init: 0.0; sleep→continue loop;
        # second deadline check (inside session-None branch): 9999.0 → timeout.
        mono_values = iter([0.0, 99999.0])
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.time.monotonic", lambda: next(mono_values, 99999.0)
        )
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)

        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "wait", "GEN-535I", "--client", "genhealth"]
        )
        assert result.exit_code == _WAIT_EXIT_TIMEOUT

    def test_requeue_stale_transcript_sentinel_not_reported_terminal(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Regression for #2397: a stale transcript sentinel from a PRIOR
        run must not be reported terminal once ``session.last_result`` has
        been reset by requeue (``_reset_for_same_stage_requeue`` clears only
        ``TicketTask`` fields, leaving a fresh ``Session`` with
        ``last_result=None`` -- but the old transcript file, and any
        terminal-shaped sentinel written into it, can still be sitting in
        the worktree). The wait must keep polling to the hard ceiling
        instead of trusting that leftover transcript sentinel.
        """
        fake_home = tmp_path / "fake-home"
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        monkeypatch.setattr("cw._util.Path.home", lambda: fake_home)

        worktree = tmp_path / "wt" / "auto-dev-2397"
        worktree.mkdir(parents=True)

        session_id = "sess2397a"
        csid = "uuid-2397a-csid"
        # Stale sentinel left in the transcript from the PRIOR run.
        _write_stop_hook_transcript(fake_home, worktree, csid, self._SHIPPED_SENTINEL)
        self._seed_running_task("GEN-2397A", session_id)

        # Freshly-requeued session: last_result=None, exactly as after
        # _reset_for_same_stage_requeue's post-requeue reclaim.
        session = self._make_running_session(
            session_id, worktree, claude_session_id=csid
        )
        state = CwState(sessions=[session])
        from cw.config import save_state as _save_state

        _save_state(state)

        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        # First monotonic() sets the deadline; the next poll's deadline check
        # is already past it, so a non-terminal first pass exits 124.
        clock = iter([0.0, 100000.0, 200000.0])
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.monotonic", lambda: next(clock))

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-2397A", "--client", "genhealth"],
        )
        assert result.exit_code == 124, result.output
        assert "SHIPPED" not in result.output

    def test_last_result_terminal_reported_with_source_stop_hook_harvest(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """``session.last_result`` (Step 2a) is terminal-reported, sourced
        from ``STOP_HOOK_HARVEST`` -- no transcript needs to exist.
        """
        import json as _json

        from cw.auto_dev_result import parse_stdout

        worktree = tmp_path / "wt" / "auto-dev-2397b1"
        worktree.mkdir(parents=True)

        session_id = "sess2397b1"
        self._seed_running_task("GEN-2397B1", session_id)

        last_result = parse_stdout(self._SHIPPED_SENTINEL).model_dump(mode="json")
        session = self._make_running_session(
            session_id,
            worktree,
            last_result=last_result,
            last_result_source=LastResultSource.STOP_HOOK_HARVEST,
        )
        from cw.config import save_state as _save_state

        _save_state(CwState(sessions=[session]))

        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        # Advancing (not frozen) clock: Step 2a short-circuits on the very
        # first iteration post-fix regardless of clock shape, but pre-fix
        # there is no transcript/csid for the old branch to find a sentinel
        # in, so a frozen clock would spin forever instead of hitting the
        # deadline -- this bounded clock keeps a pre-fix run fast (exit 124)
        # rather than hanging.
        clock = iter([0.0, 100000.0])
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.time.monotonic", lambda: next(clock, 100000.0)
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-2397B1", "--client", "genhealth", "--json"],
        )
        assert result.exit_code == 0, result.output
        payload = _json.loads(result.output.strip())
        assert payload["state"] == "terminal"
        assert payload["sentinel_status"] == "shipped"
        assert payload["last_result_source"] == LastResultSource.STOP_HOOK_HARVEST.value

    def test_last_result_terminal_reported_with_source_emit_cli(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Same as the ``STOP_HOOK_HARVEST`` case, sourced from ``EMIT_CLI``."""
        import json as _json

        from cw.auto_dev_result import parse_stdout

        worktree = tmp_path / "wt" / "auto-dev-2397b2"
        worktree.mkdir(parents=True)

        session_id = "sess2397b2"
        self._seed_running_task("GEN-2397B2", session_id)

        last_result = parse_stdout(self._SHIPPED_SENTINEL).model_dump(mode="json")
        session = self._make_running_session(
            session_id,
            worktree,
            last_result=last_result,
            last_result_source=LastResultSource.EMIT_CLI,
        )
        from cw.config import save_state as _save_state

        _save_state(CwState(sessions=[session]))

        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        # See test_last_result_terminal_reported_with_source_stop_hook_harvest
        # for why this uses an advancing clock rather than a frozen one.
        clock = iter([0.0, 100000.0])
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.time.monotonic", lambda: next(clock, 100000.0)
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-2397B2", "--client", "genhealth", "--json"],
        )
        assert result.exit_code == 0, result.output
        payload = _json.loads(result.output.strip())
        assert payload["state"] == "terminal"
        assert payload["sentinel_status"] == "shipped"
        assert payload["last_result_source"] == LastResultSource.EMIT_CLI.value

    def test_intermediate_stage_complete_before_last_result_keeps_polling(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A ``stage_complete`` payload in ``session.last_result`` is not
        terminal -- ``INTERMEDIATE_ADVANCE_STATUSES`` excludes it from Step
        2a exactly as it does from the (demoted) transcript path, since
        ``last_result`` can legitimately hold a mid-pipeline stage hand-off.
        """
        from cw.auto_dev_result import parse_stdout

        worktree = tmp_path / "wt" / "auto-dev-2397c"
        worktree.mkdir(parents=True)

        session_id = "sess2397c"
        self._seed_running_task("GEN-2397C", session_id)

        sentinel_text = (
            self._SHIPPED_SENTINEL.replace(
                '"status": "shipped"', '"status": "stage_complete"'
            )
            .replace(
                '"stage_reached": "stage5_post_create"',
                '"stage_reached": "stage2_impl"',
            )
            .replace(
                '"pr": {"number": 535, '
                '"url": "https://github.com/foo/bar/pull/535", '
                '"auto_merge": true, "base": "main"}',
                '"pr": null',
            )
        )
        last_result = parse_stdout(sentinel_text).model_dump(mode="json")
        session = self._make_running_session(
            session_id,
            worktree,
            last_result=last_result,
            last_result_source=LastResultSource.STOP_HOOK_HARVEST,
        )
        from cw.config import save_state as _save_state

        _save_state(CwState(sessions=[session]))

        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        clock = iter([0.0, 100000.0, 200000.0])
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.monotonic", lambda: next(clock))

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-2397C", "--client", "genhealth"],
        )
        assert result.exit_code == 124, result.output
        assert "FAILED" not in result.output

    def test_stale_attention_not_suppressed_by_leftover_terminal_transcript_sentinel(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A leftover terminal-shaped transcript sentinel must not suppress
        ATTENTION (regression for the ``_check_stale_attention`` guard fix).

        Mirrors ``test_attention_stale_not_in_roster``, but the mocked
        ``_parse_sentinel_from_transcript`` returns a terminal-shaped
        ``AutoDevResult`` (a leftover sentinel from a prior run sitting in a
        stale, dead worktree) instead of ``None`` -- exactly #2397's scenario
        once the transcript-terminal branch is removed. Only a
        ``BlockedResult`` sentinel is allowed to suppress ATTENTION (the
        partial-write guard); a terminal-shaped ``AutoDevResult`` must not.
        """
        import json as _json

        from cw.auto_dev_result import parse_stdout
        from cw.cli.dev_queue._group import _WAIT_EXIT_ATTENTION

        worktree = tmp_path / "wt" / "auto-dev-2397d"
        worktree.mkdir(parents=True)

        session_id = "sess2397d"
        surface_ref = "deadbeef"  # 8-char hex
        csid = "uuid-2397d"

        self._seed_running_task("GEN-2397D", session_id)

        started = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        session = self._make_running_session(
            session_id,
            worktree,
            claude_session_id=csid,
            surface_ref=surface_ref,
            started_at=started,
        )
        state = CwState(sessions=[session])
        from cw.config import save_state as _save_state

        _save_state(state)

        monkeypatch.setattr(
            "cw.cli.dev_queue.wait._parse_sentinel_from_transcript",
            lambda *_a, **_kw: parse_stdout(self._SHIPPED_SENTINEL),
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait._transcript_age_seconds",
            lambda *_a, **_kw: 99999.0,  # very stale
        )

        from cw.native_daemon import FakeNativeDaemonClient

        fake_daemon = FakeNativeDaemonClient()
        # Don't add surface_ref to roster → not in roster.
        monkeypatch.setattr(
            "cw.cli.dev_queue.wait.get_native_daemon_client", lambda: fake_daemon
        )

        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.monotonic", lambda: 0.0)

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "wait", "GEN-2397D", "--client", "genhealth", "--json"],
        )
        assert result.exit_code == _WAIT_EXIT_ATTENTION, result.output
        payload = _json.loads(result.output.strip())
        assert payload["state"] == "attention"
        assert payload["sentinel_status"] is None


# ---------------------------------------------------------------------------
# TestDevQueueWaitDuplicateResolution (GitHub issue #579)
# ---------------------------------------------------------------------------


class TestDevQueueWaitDuplicateResolution:
    """Fast-path uses _find_ticket to prefer live task over stale terminal."""

    def test_wait_resolves_live_task_over_cancelled(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CANCELLED + RUNNING for same ticket — fast-path must not short-circuit.

        With a near-zero --timeout (0 now means no limit, #2693), a
        non-terminal task triggers exit 124 (timeout).
        If the fast-path mistakenly binds to CANCELLED it would exit 1.
        """
        from datetime import UTC, datetime, timedelta

        from cw.cli.dev_queue._group import _WAIT_EXIT_TIMEOUT
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        old_ts = datetime(2025, 5, 1, tzinfo=UTC)
        new_ts = old_ts + timedelta(hours=1)

        store = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="GEN-579C",
                    client="genhealth",
                    status=QueueItemStatus.CANCELLED,
                    created_at=old_ts,
                ),
                TicketTask(
                    ticket_id="GEN-579C",
                    client="genhealth",
                    status=QueueItemStatus.RUNNING,
                    session_id="sess-live",
                    created_at=new_ts,
                ),
            ]
        )
        save_dev_queue(store)

        # Prevent consume_completed_sessions from doing real dispatch work
        monkeypatch.setattr(
            "cw.dev_queue.lifecycle.consume_completed_sessions", lambda: 0
        )
        monkeypatch.setattr("cw.cli.dev_queue.wait.time.sleep", lambda _: None)

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "wait",
                "GEN-579C",
                "--client",
                "genhealth",
                "--timeout",
                "0.01",
            ],
        )
        # exit 124 = timeout hit on non-terminal task (RUNNING was found)
        # exit 1   = CANCELLED was resolved as the fast-path result (the bug)
        assert result.exit_code == _WAIT_EXIT_TIMEOUT, (
            f"Expected timeout (124) but got {result.exit_code}.\n"
            f"Output: {result.output}"
        )


class TestResultValidate:
    def _valid_payload(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "ticket_id": "GEN-1234",
            "status": "shipped",
            "stage_reached": "stage5_post_create",
            "scope": {
                "tier": "small",
                "files": 3,
                "lines_estimate": 42,
                "lines_actual": 47,
                "forbidden_touched": False,
            },
            "plan_source": "linear_existing",
            "branch": "dev/gen-1234-fix-login",
            "worktree_path": "/tmp/wt/gen-1234",
            "fork_point_sha": "abc1234",
            "commits": ["sha1", "sha2"],
            "pr": {
                "number": 42,
                "url": "https://github.com/foo/bar/pull/42",
                "auto_merge": True,
                "base": "main",
            },
            "review": {"must_fix_initial": 0, "should_fix": 1, "fix_cycles_used": 0},
            "health": {
                "lowest_agent_confidence": "MEDIUM",
                "any_incomplete_risk": False,
                "shortcuts": [],
                "recommendation": "PROCEED",
                "downgrade_applied": False,
                "fix_loop_escalated": False,
            },
            "friction_highlights": [],
            "blocker": None,
            "next_actions": ["wait_for_ci"],
        }

    def test_valid_json_stdin_exits_zero_with_normalized_json(self) -> None:
        runner = CliRunner()
        valid_json = json.dumps(self._valid_payload())
        result = runner.invoke(main, ["result", "validate", "-"], input=valid_json)
        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert parsed["status"] == "shipped"

    def test_invalid_json_stdin_exits_nonzero_with_error_in_output(self) -> None:
        runner = CliRunner()
        bad_payload = json.dumps({"status": "shipped", "schema_version": 1})
        result = runner.invoke(main, ["result", "validate", "-"], input=bad_payload)
        assert result.exit_code != 0
        assert len(result.output) > 0

    def test_malformed_json_stdin_exits_nonzero(self) -> None:
        runner = CliRunner()
        bad_input = "not-valid-json{"
        result = runner.invoke(main, ["result", "validate", "-"], input=bad_input)
        assert result.exit_code != 0
        assert "json:" in result.output

    def test_valid_json_file_path_exits_zero(self, tmp_path: Path) -> None:
        import pathlib

        payload_file = pathlib.Path(tmp_path) / "payload.json"
        payload_file.write_text(json.dumps(self._valid_payload()))
        runner = CliRunner()
        result = runner.invoke(main, ["result", "validate", str(payload_file)])
        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert parsed["status"] == "shipped"


# ---------------------------------------------------------------------------
# cw doctor --reap <SESSION> targeted reap tests (GitHub #555)
# ---------------------------------------------------------------------------


class TestDoctorTargetedReap:
    """cw doctor --reap <SESSION> reaps a specific session by id or name."""

    def test_targeted_reap_by_id(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--reap <id> reaps session and exits 0."""
        from pathlib import Path as _Path

        from cw.config import load_state, save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import (
            CwState,
            DevQueueStore,
            QueueItemStatus,
            SessionPurpose,
            SessionStatus,
            TicketTask,
        )
        from cw.native_daemon import FakeNativeDaemonClient

        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", FakeNativeDaemonClient
        )

        from cw.models import Session

        sess = Session(
            id="cli-reap-1",
            name="client-a/auto-dev/cli-ticket-1",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=_Path("/tmp/ws"),
        )
        save_state(CwState(sessions=[sess]))
        task = TicketTask(
            ticket_id="cli-ticket-1",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="cli-reap-1",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(main, ["doctor", "--reap", "cli-reap-1"])

        assert result.exit_code == 0, result.output
        state = load_state()
        updated = next(s for s in state.sessions if s.id == "cli-reap-1")
        assert updated.status == SessionStatus.COMPLETED
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "cli-ticket-1")
        assert t.status == QueueItemStatus.PENDING

    def test_targeted_reap_not_found_exits_1(self, tmp_config_dir: Path) -> None:
        """--reap <non-existent> exits 1 with error message."""
        from cw.config import save_state
        from cw.dev_queue import save_dev_queue
        from cw.models import CwState, DevQueueStore

        save_state(CwState(sessions=[]))
        save_dev_queue(DevQueueStore(tasks=[]))

        runner = CliRunner()
        result = runner.invoke(main, ["doctor", "--reap", "no-such-session"])

        assert result.exit_code == 1
        assert "no-such-session" in result.output

    def test_regression_542_doctor_reap_without_session_still_works(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--reap without SESSION arg invokes run_doctor (no regression)."""
        from cw.doctor import CheckResult

        monkeypatch.setattr(
            "cw.doctor.core._check_claude_version",
            lambda: CheckResult("claude-version", ok=True, detail="stubbed"),
        )

        runner = CliRunner()
        result = runner.invoke(main, ["doctor", "--reap"])

        # exits 0 on healthy env (stub ensures claude version check passes)
        assert result.exit_code == 0, result.output

    def test_session_arg_without_reap_flag_warns(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SESSION arg without --reap emits a warning on stderr."""
        from cw.doctor import CheckResult

        monkeypatch.setattr(
            "cw.doctor.core._check_claude_version",
            lambda: CheckResult("claude-version", ok=True, detail="stubbed"),
        )

        runner = CliRunner()
        result = runner.invoke(main, ["doctor", "some-session-id"])

        assert "SESSION argument has no effect without --reap" in result.output


# ---------------------------------------------------------------------------
# TestLaneCli — cw lane ls / add / rm / pause / resume
# ---------------------------------------------------------------------------


class TestLaneLs:
    def test_lane_ls_lists_declared_lanes(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="urgent")],
            ),
            ensure_workspaces=True,
        )
        runner = CliRunner()
        result = runner.invoke(main, ["lane", "ls", "acme"])
        assert result.exit_code == 0, result.output
        assert "default" in result.output
        assert "urgent" in result.output

    def test_lane_ls_json_output(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="urgent")],
            ),
            ensure_workspaces=True,
        )
        runner = CliRunner()
        result = runner.invoke(main, ["lane", "ls", "acme", "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        names = [item["name"] for item in data]
        assert "default" in names
        assert "urgent" in names

    def test_lane_ls_accepts_client_option(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """cw lane ls -c/--client acme works like the CLIENT positional (#1607)."""
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="urgent")],
            ),
            ensure_workspaces=True,
        )
        runner = CliRunner()
        result = runner.invoke(cli=main, args=["lane", "ls", "-c", "acme"])
        assert result.exit_code == 0, result.output
        assert "default" in result.output
        assert "urgent" in result.output

    def test_lane_ls_rejects_positional_and_option_together(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="urgent")],
            ),
            ensure_workspaces=True,
        )
        runner = CliRunner()
        result = runner.invoke(cli=main, args=["lane", "ls", "acme", "-c", "acme"])
        assert result.exit_code != 0
        out = result.output.lower()
        assert "positional" in out
        assert "-c" in out or "--client" in out

    def test_lane_ls_rejects_missing_client(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        runner = CliRunner()
        result = runner.invoke(cli=main, args=["lane", "ls"])
        assert result.exit_code != 0
        assert "missing" in result.output.lower()

    # --- #2696: pause cause and resume hint -------------------------------

    _T0 = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)

    def _write_acme(self, tmp_path: Path, *, declared_pause: bool = False) -> None:
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[
                    LaneConfig(name="default", paused=declared_pause),
                    LaneConfig(name="urgent"),
                ],
            ),
            ensure_workspaces=True,
        )

    def _save_default_override(self, override: LaneConcurrencyOverride) -> None:
        from cw.config import _save_concurrency_overrides
        from cw.models import ConcurrencyOverrides

        _save_concurrency_overrides(
            ConcurrencyOverrides(lanes={"acme/default": override})
        )

    def _ls(self, *args: str) -> Result:
        with freeze_time(self._T0 + timedelta(minutes=5)):
            result = CliRunner().invoke(main, ["lane", "ls", *args])
        assert result.exit_code == 0, result.output
        return result

    def test_lane_ls_circuit_breaker_pause_text_and_json(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        self._write_acme(tmp_path)
        self._save_default_override(
            LaneConcurrencyOverride(
                paused=True,
                paused_at=self._T0,
                pause_source="circuit_breaker",
                pause_trigger="spawn_errors",
                consecutive_spawn_errors=3,
                recent_spawn_errors=["boom"],
                circuit_trip_streak=1,
                circuit_auto_resume_at=self._T0 + timedelta(minutes=15),
            )
        )

        lines = self._ls("acme").output.splitlines()

        row = next(i for i, ln in enumerate(lines) if ln.startswith("default "))
        assert lines[row].endswith(" True")
        assert lines[row + 1 : row + 6] == [
            "  paused since 2026-10-18T12:00:00Z (5m ago) by circuit_breaker"
            " (spawn errors, trip #1)",
            "    last spawn errors (oldest first):",
            "      - boom",
            "    auto-resume: 2026-10-18T12:15:00Z (in 10m)",
            "    resume: cw lane resume acme default",
        ]
        assert lines[row + 6].startswith("urgent ")

        data = json.loads(self._ls("acme", "--json").output)
        by_name = {item["name"]: item for item in data}
        assert by_name["default"]["paused"] is True
        assert by_name["default"]["pause"] == {
            "client": "acme",
            "lane": "default",
            "source": "circuit_breaker",
            "trigger": "spawn_errors",
            "since": "2026-10-18T12:00:00Z",
            "trip_streak": 1,
            "recent_errors": ["boom"],
            "auto_resume_at": "2026-10-18T12:15:00Z",
            "auto_resume_enabled": True,
            "resume_command": "cw lane resume acme default",
        }
        assert by_name["urgent"]["pause"] is None

    def test_lane_ls_operator_pause(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        self._write_acme(tmp_path)
        self._save_default_override(
            LaneConcurrencyOverride(
                paused=True, paused_at=self._T0, pause_source="operator"
            )
        )

        out = self._ls("-c", "acme").output

        assert "  paused since 2026-10-18T12:00:00Z (5m ago) by operator" in out
        assert "    auto-resume: no (operator-held)" in out

    def test_lane_ls_legacy_pause(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        self._write_acme(tmp_path)
        self._save_default_override(LaneConcurrencyOverride(paused=True))

        out = self._ls("acme").output
        data = json.loads(self._ls("acme", "--json").output)

        assert "  paused: legacy, since unknown (no pause metadata recorded)" in out
        assert data[0]["pause"]["source"] == "legacy"

    def test_lane_ls_declared_pause(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        self._write_acme(tmp_path, declared_pause=True)

        out = self._ls("acme").output
        data = json.loads(self._ls("acme", "--json").output)

        assert "  paused: declared in clients.yaml" in out
        assert data[0]["pause"]["source"] == "declared"

    def test_lane_ls_unpaused_lanes_have_null_pause(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        self._write_acme(tmp_path)

        out = self._ls("acme").output
        data = json.loads(self._ls("acme", "--json").output)

        assert "paused" not in out.replace("PAUSED", "")
        assert [item["pause"] for item in data] == [None, None]


class TestLaneAdd:
    def test_lane_add_writes_clients_yaml(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        write_clients_yaml(ClientSpec("acme", tmp_path / "ws"), ensure_workspaces=True)

        runner = CliRunner()
        result = runner.invoke(main, ["lane", "add", "acme", "fast"])
        assert result.exit_code == 0, result.output
        assert "fast" in result.output

        from cw.config import load_clients

        client = load_clients()["acme"]
        lane_names = [ln.name for ln in client.effective_lanes]
        assert "fast" in lane_names

    def test_lane_add_emits_lane_created_event(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        write_clients_yaml(ClientSpec("acme", tmp_path / "ws"), ensure_workspaces=True)
        from cw.events import read_events
        from cw.models import OrchestratorEventType

        runner = CliRunner()
        result = runner.invoke(main, ["lane", "add", "acme", "fast"])
        assert result.exit_code == 0, result.output

        events = read_events()
        lane_events = [
            e for e in events if e.type == OrchestratorEventType.LANE_CREATED
        ]
        assert len(lane_events) == 1
        assert lane_events[0].payload["lane"] == "fast"
        assert lane_events[0].payload["client"] == "acme"

    def test_lane_add_duplicate_hard_fails(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        write_clients_yaml(
            ClientSpec("acme", tmp_path / "ws", lanes=[LaneConfig(name="default")]),
            ensure_workspaces=True,
        )
        runner = CliRunner()
        result = runner.invoke(main, ["lane", "add", "acme", "default"])
        assert result.exit_code != 0
        assert "already" in result.output.lower() or "exists" in result.output.lower()

    def test_lane_add_accepts_client_option(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """cw lane add fast -c acme works like the CLIENT positional (#1607)."""
        write_clients_yaml(ClientSpec("acme", tmp_path / "ws"), ensure_workspaces=True)

        runner = CliRunner()
        result = runner.invoke(cli=main, args=["lane", "add", "fast", "-c", "acme"])
        assert result.exit_code == 0, result.output

        from cw.config import load_clients

        client = load_clients()["acme"]
        lane_names = [ln.name for ln in client.effective_lanes]
        assert "fast" in lane_names


class TestLaneRm:
    def test_lane_rm_removes_from_clients_yaml(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="fast")],
            ),
            ensure_workspaces=True,
        )
        runner = CliRunner()
        result = runner.invoke(main, ["lane", "rm", "acme", "fast"])
        assert result.exit_code == 0, result.output

        from cw.config import load_clients

        client = load_clients()["acme"]
        lane_names = [ln.name for ln in client.effective_lanes]
        assert "fast" not in lane_names

    def test_lane_rm_with_active_tasks_hard_fails(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="urgent")],
            ),
            ensure_workspaces=True,
        )
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="ACM-1",
            client="acme",
            status=QueueItemStatus.PENDING,
            lane="urgent",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(main, ["lane", "rm", "acme", "urgent"])
        assert result.exit_code != 0

    def test_lane_rm_blocked_by_awaiting_signoff_task(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """AWAITING_OPERATOR_SIGNOFF blocks lane removal like BLOCKED_ON_USER (#990)."""
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="urgent")],
            ),
            ensure_workspaces=True,
        )
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="ACM-2",
            client="acme",
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
            lane="urgent",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(main, ["lane", "rm", "acme", "urgent"])
        assert result.exit_code != 0

    def test_lane_rm_accepts_client_option(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """cw lane rm fast -c acme works like the CLIENT positional (#1607)."""
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="fast")],
            ),
            ensure_workspaces=True,
        )
        runner = CliRunner()
        result = runner.invoke(cli=main, args=["lane", "rm", "fast", "-c", "acme"])
        assert result.exit_code == 0, result.output

        from cw.config import load_clients

        client = load_clients()["acme"]
        lane_names = [ln.name for ln in client.effective_lanes]
        assert "fast" not in lane_names

    def test_lane_rm_rejects_positional_and_option_together(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="fast")],
            ),
            ensure_workspaces=True,
        )
        runner = CliRunner()
        result = runner.invoke(
            cli=main,
            args=["lane", "rm", "acme", "fast", "-c", "beta"],
        )
        assert result.exit_code != 0

    def test_lane_rm_rejects_missing_client(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        runner = CliRunner()
        result = runner.invoke(cli=main, args=["lane", "rm", "fast"])
        assert result.exit_code != 0


class TestLanePauseResume:
    def test_lane_pause_writes_override_and_emits_event(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="slow")],
            ),
            ensure_workspaces=True,
        )
        from cw.events import read_events
        from cw.models import OrchestratorEventType

        runner = CliRunner()
        result = runner.invoke(main, ["lane", "pause", "acme", "slow"])
        assert result.exit_code == 0, result.output

        events = read_events()
        paused_events = [
            e for e in events if e.type == OrchestratorEventType.LANE_PAUSED
        ]
        assert len(paused_events) == 1
        assert paused_events[0].payload["client"] == "acme"
        assert paused_events[0].payload["lane"] == "slow"
        assert paused_events[0].payload["source"] == "operator"

    def test_lane_resume_writes_override_and_emits_event(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="slow")],
            ),
            ensure_workspaces=True,
        )
        from cw.events import read_events
        from cw.models import OrchestratorEventType

        runner = CliRunner()
        runner.invoke(main, ["lane", "pause", "acme", "slow"])
        result = runner.invoke(main, ["lane", "resume", "acme", "slow"])
        assert result.exit_code == 0, result.output

        events = read_events()
        resumed_events = [
            e for e in events if e.type == OrchestratorEventType.LANE_RESUMED
        ]
        assert len(resumed_events) == 1
        assert resumed_events[0].payload["client"] == "acme"
        assert resumed_events[0].payload["lane"] == "slow"
        assert resumed_events[0].payload["source"] == "operator"

    def test_lane_resume_resets_consecutive_spawn_errors(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """cw lane resume clears the breaker's consecutive_spawn_errors counter."""
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="slow")],
            ),
            ensure_workspaces=True,
        )
        from cw.config import (
            _load_concurrency_overrides,
            _save_concurrency_overrides,
        )
        from cw.models import ConcurrencyOverrides, LaneConcurrencyOverride

        _save_concurrency_overrides(
            ConcurrencyOverrides(
                lanes={
                    "acme/slow": LaneConcurrencyOverride(
                        paused=True,
                        consecutive_spawn_errors=5,
                        consecutive_worktree_errors=4,
                    )
                }
            )
        )

        runner = CliRunner()
        result = runner.invoke(main, ["lane", "resume", "acme", "slow"])
        assert result.exit_code == 0, result.output

        override = _load_concurrency_overrides().lanes["acme/slow"]
        assert override.consecutive_spawn_errors == 0
        assert override.consecutive_worktree_errors == 0
        assert override.paused is False

    def _write_acme_slow(self, tmp_path: Path) -> None:
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="slow")],
            ),
            ensure_workspaces=True,
        )

    def test_lane_pause_stamps_an_operator_hold(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#2696: an operator pause is sticky -- no auto-resume schedule."""
        from cw.config import _load_concurrency_overrides, _save_concurrency_overrides
        from cw.models import ConcurrencyOverrides

        self._write_acme_slow(tmp_path)
        t0 = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)
        _save_concurrency_overrides(
            ConcurrencyOverrides(
                lanes={
                    "acme/slow": LaneConcurrencyOverride(
                        paused=True,
                        pause_source="circuit_breaker",
                        pause_trigger="spawn_errors",
                        circuit_auto_resume_at=t0,
                        circuit_half_open=True,
                    )
                }
            )
        )

        with freeze_time(datetime(2026, 10, 18, 13, 19, 36, 961607, tzinfo=UTC)):
            result = CliRunner().invoke(main, ["lane", "pause", "acme", "slow"])
        assert result.exit_code == 0, result.output

        override = _load_concurrency_overrides().lanes["acme/slow"]
        assert override.paused is True
        assert override.paused_at == datetime(2026, 10, 18, 13, 19, 36, tzinfo=UTC)
        assert override.pause_source == "operator"
        assert override.pause_trigger is None
        assert override.circuit_auto_resume_at is None
        assert override.circuit_half_open is False

    def test_lane_resume_clears_the_pause_metadata_but_keeps_the_streak(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.config import _load_concurrency_overrides, _save_concurrency_overrides
        from cw.models import ConcurrencyOverrides

        self._write_acme_slow(tmp_path)
        t0 = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)
        _save_concurrency_overrides(
            ConcurrencyOverrides(
                lanes={
                    "acme/slow": LaneConcurrencyOverride(
                        paused=True,
                        paused_at=t0,
                        pause_source="circuit_breaker",
                        pause_trigger="worktree_errors",
                        consecutive_spawn_errors=2,
                        consecutive_worktree_errors=9,
                        recent_spawn_errors=["boom"],
                        circuit_trip_streak=2,
                        circuit_auto_resume_at=t0,
                        circuit_half_open=True,
                    )
                }
            )
        )

        result = CliRunner().invoke(main, ["lane", "resume", "acme", "slow"])
        assert result.exit_code == 0, result.output

        override = _load_concurrency_overrides().lanes["acme/slow"]
        assert override.paused is False
        assert override.consecutive_spawn_errors == 0
        assert override.consecutive_worktree_errors == 0
        assert override.paused_at is None
        assert override.pause_source is None
        assert override.pause_trigger is None
        assert override.recent_spawn_errors == []
        assert override.circuit_auto_resume_at is None
        assert override.circuit_half_open is False
        assert override.circuit_trip_streak == 2

    def test_lane_pause_accepts_client_option(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """cw lane pause slow -c acme works like the CLIENT positional (#1607)."""
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="slow")],
            ),
            ensure_workspaces=True,
        )
        from cw.events import read_events
        from cw.models import OrchestratorEventType

        runner = CliRunner()
        result = runner.invoke(cli=main, args=["lane", "pause", "slow", "-c", "acme"])
        assert result.exit_code == 0, result.output

        events = read_events()
        paused_events = [
            e for e in events if e.type == OrchestratorEventType.LANE_PAUSED
        ]
        assert len(paused_events) == 1
        assert paused_events[0].payload["client"] == "acme"
        assert paused_events[0].payload["lane"] == "slow"

    def test_lane_resume_accepts_client_option(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """cw lane resume slow -c acme works like the CLIENT positional (#1607)."""
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="slow")],
            ),
            ensure_workspaces=True,
        )
        from cw.events import read_events
        from cw.models import OrchestratorEventType

        runner = CliRunner()
        runner.invoke(cli=main, args=["lane", "pause", "slow", "-c", "acme"])
        result = runner.invoke(cli=main, args=["lane", "resume", "slow", "-c", "acme"])
        assert result.exit_code == 0, result.output

        events = read_events()
        resumed_events = [
            e for e in events if e.type == OrchestratorEventType.LANE_RESUMED
        ]
        assert len(resumed_events) == 1
        assert resumed_events[0].payload["client"] == "acme"
        assert resumed_events[0].payload["lane"] == "slow"


# ---------------------------------------------------------------------------
# TestConfigGroup — cw config / cw config show / cw config concurrency
# ---------------------------------------------------------------------------


class TestConfigGroup:
    def test_config_bare_shows_config(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """cw config (bare) calls show_config (backward compat)."""
        write_clients_yaml(ClientSpec("acme", tmp_path / "ws"), ensure_workspaces=True)
        runner = CliRunner()
        with patch("cw.cli.config_cmds.show_config") as mock_cfg:
            result = runner.invoke(main, ["config"])
            assert result.exit_code == 0, result.output
            mock_cfg.assert_called_once()

    def test_config_show_subcommand(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        """cw config show calls show_config."""
        write_clients_yaml(ClientSpec("acme", tmp_path / "ws"), ensure_workspaces=True)
        runner = CliRunner()
        with patch("cw.cli.config_cmds.show_config") as mock_cfg:
            result = runner.invoke(main, ["config", "show"])
            assert result.exit_code == 0, result.output
            mock_cfg.assert_called_once()

    def test_config_show_removed_local_backend_exits_1_with_the_removal_text(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#3995: a clients.yaml naming backend: local fails the load, no fallback."""
        ws_dir = tmp_path / "ws"
        ws_dir.mkdir()
        (tmp_config_dir / ".config" / "cw" / "clients.yaml").write_text(
            "clients:\n"
            "  acme:\n"
            f"    workspace_path: {ws_dir}\n"
            "    pipeline:\n"
            "      executors:\n"
            "        impl:\n"
            "          backend: local\n"
        )
        result = CliRunner().invoke(main, ["config", "show"])
        assert result.exit_code == 1
        assert (
            "the 'local' (aider) executor backend was removed (#3995" in result.output
        )

    def test_config_concurrency_get(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        """cw config concurrency get exits 0 and shows concurrency layers."""
        runner = CliRunner()
        result = runner.invoke(main, ["config", "concurrency", "get"])
        assert result.exit_code == 0, result.output
        # Should show declared/override/effective layers
        out = result.output.lower()
        assert "declared" in out or "effective" in out or "ceiling" in out

    def test_config_concurrency_get_json(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """cw config concurrency get --json emits valid JSON."""
        runner = CliRunner()
        result = runner.invoke(main, ["config", "concurrency", "get", "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert "declared" in data or "effective" in data

    def test_config_concurrency_set_max_parallel_clients(
        self, tmp_config_dir: Path
    ) -> None:
        """cw config concurrency set max_parallel_clients=4 writes override store."""
        from cw.config import load_effective_config

        runner = CliRunner()
        result = runner.invoke(
            main, ["config", "concurrency", "set", "max_parallel_clients=4"]
        )
        assert result.exit_code == 0, result.output

        effective = load_effective_config()
        assert effective.max_parallel_clients == 4

    def test_config_concurrency_clear_all(self, tmp_config_dir: Path) -> None:
        """cw config concurrency clear removes all overrides."""
        from cw.config import load_effective_config

        # Set a value first
        runner = CliRunner()
        runner.invoke(main, ["config", "concurrency", "set", "max_parallel_clients=3"])
        # Clear all
        result = runner.invoke(main, ["config", "concurrency", "clear"])
        assert result.exit_code == 0, result.output

        effective = load_effective_config()
        assert effective.max_parallel_clients is None

    def test_config_concurrency_clear_single_key(self, tmp_config_dir: Path) -> None:
        """cw config concurrency clear max_parallel_clients removes that key only."""
        from cw.config import load_effective_config

        runner = CliRunner()
        runner.invoke(main, ["config", "concurrency", "set", "max_parallel_clients=3"])
        result = runner.invoke(
            main, ["config", "concurrency", "clear", "max_parallel_clients"]
        )
        assert result.exit_code == 0, result.output

        effective = load_effective_config()
        assert effective.max_parallel_clients is None

    def test_config_concurrency_set_no_equals_fails(self, tmp_config_dir: Path) -> None:
        """cw config concurrency set without = in assignment exits non-zero."""
        runner = CliRunner()
        result = runner.invoke(
            main, ["config", "concurrency", "set", "max_parallel_clients4"]
        )
        assert result.exit_code != 0
        assert "key=value" in result.output or "Expected" in result.output

    def test_config_concurrency_set_unknown_key_fails(
        self, tmp_config_dir: Path
    ) -> None:
        """cw config concurrency set unknown_key=1 exits non-zero."""
        runner = CliRunner()
        result = runner.invoke(main, ["config", "concurrency", "set", "unknown_key=1"])
        assert result.exit_code != 0
        assert (
            "Unknown concurrency key" in result.output or "Supported" in result.output
        )

    def test_config_concurrency_set_non_integer_fails(
        self, tmp_config_dir: Path
    ) -> None:
        """cw config concurrency set max_parallel_clients=abc exits non-zero."""
        runner = CliRunner()
        result = runner.invoke(
            main, ["config", "concurrency", "set", "max_parallel_clients=abc"]
        )
        assert result.exit_code != 0
        assert "integer" in result.output or "must be" in result.output


# ---------------------------------------------------------------------------
# TestDevQueueAddLane — cw dev-queue add --lane
# ---------------------------------------------------------------------------


class TestDevQueueAddLane:
    def test_dev_queue_add_default_lane(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """--lane default (implicit) routes to default lane."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path / "ws", lanes=[LaneConfig(name="default")]),
            ensure_workspaces=True,
        )
        from cw.dev_queue import load_dev_queue
        from cw.models import DEFAULT_LANE

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "add", "ACM-1", "-c", "acme"])
        assert result.exit_code == 0, result.output

        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == "ACM-1")
        assert task.lane == DEFAULT_LANE

    def test_dev_queue_add_explicit_lane(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """--lane fast routes to the fast lane."""
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="fast")],
            ),
            ensure_workspaces=True,
        )
        from cw.dev_queue import load_dev_queue

        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "add", "ACM-2", "-c", "acme", "--lane", "fast"]
        )
        assert result.exit_code == 0, result.output

        store = load_dev_queue()
        task = next(t for t in store.tasks if t.ticket_id == "ACM-2")
        assert task.lane == "fast"

    def test_dev_queue_add_undeclared_lane_hard_fails(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """--lane undeclared exits non-zero with helpful message."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path / "ws", lanes=[LaneConfig(name="default")]),
            ensure_workspaces=True,
        )
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "add", "ACM-3", "-c", "acme", "--lane", "undeclared"]
        )
        assert result.exit_code != 0
        assert "undeclared" in result.output or "Lane" in result.output


# ---------------------------------------------------------------------------
# TestDevQueueMove — cw dev-queue move
# ---------------------------------------------------------------------------


class TestDevQueueMove:
    def test_dev_queue_move_pending_ticket(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """cw dev-queue move moves PENDING ticket and emits TICKET_MOVED event."""
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="fast")],
            ),
            ensure_workspaces=True,
        )
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.events import read_events
        from cw.models import DevQueueStore, OrchestratorEventType, QueueItemStatus

        task = TicketTask(
            ticket_id="ACM-10",
            client="acme",
            status=QueueItemStatus.PENDING,
            lane="default",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "move", "ACM-10", "-c", "acme", "--to", "fast"],
        )
        assert result.exit_code == 0, result.output

        store = load_dev_queue()
        moved = next(t for t in store.tasks if t.ticket_id == "ACM-10")
        assert moved.lane == "fast"

        events = read_events()
        moved_events = [
            e for e in events if e.type == OrchestratorEventType.TICKET_MOVED
        ]
        assert len(moved_events) == 1
        ev = moved_events[0]
        assert ev.payload["ticket_id"] == "ACM-10"
        assert ev.payload["from_lane"] == "default"
        assert ev.payload["to_lane"] == "fast"

    def test_dev_queue_move_running_task_hard_fails(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """cw dev-queue move on RUNNING task exits non-zero."""
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path / "ws",
                lanes=[LaneConfig(name="default"), LaneConfig(name="fast")],
            ),
            ensure_workspaces=True,
        )
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus

        task = TicketTask(
            ticket_id="ACM-11",
            client="acme",
            status=QueueItemStatus.RUNNING,
            lane="default",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "move", "ACM-11", "-c", "acme", "--to", "fast"],
        )
        assert result.exit_code != 0


def test_guide_exits_zero() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["guide"])
    assert result.exit_code == 0


def test_guide_output_contains_markers() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["guide"])
    assert "orchestrating a sprint" in result.output
    assert "Sprint recipe" in result.output
    assert result.output.strip()


def test_guide_documents_dropped_approval_hazard() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["guide"])
    assert "operator answer" in result.output.lower()
    assert "cw dev-queue approve" in result.output
    assert "approval evidence" in result.output.lower()
    assert "stage transitions" in result.output.lower()


class TestBoardCommand:
    def test_board_help(self) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["board", "--help"])
        assert result.exit_code == 0
        assert "--once" in result.output
        assert "--interval" in result.output
        assert "--client" in result.output

    def test_board_once_frame_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """cw board --once with empty state exits 0 and renders a frame."""
        import cw.board as board_module
        from cw.board import BoardState
        from cw.models import CwState, DevQueueStore, OrchestratorConfig

        fake_state = BoardState(
            cw_state=CwState(),
            dev_queue=DevQueueStore(),
            clients={},
            config=OrchestratorConfig(),
            now=datetime(2026, 6, 14, 12, 0, 0, tzinfo=UTC),
        )

        def _fake_load_board_state(
            *, client_filter: str | None = None, detail: bool = False
        ) -> BoardState:
            return fake_state

        monkeypatch.setattr(board_module, "_load_board_state", _fake_load_board_state)
        runner = CliRunner()
        result = runner.invoke(main, ["board", "--once"])
        assert result.exit_code == 0

    def test_board_once_frame_with_ticket(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """cw board --once with one ticket: MW-500 appears in output."""
        import cw.board as board_module
        from cw.board import BoardState
        from cw.models import (
            CwState,
            DevQueueStore,
            OrchestratorConfig,
            QueueItemStatus,
            Stage,
            TicketTask,
        )

        task = TicketTask(
            ticket_id="MW-500",
            client="acme",
            status=QueueItemStatus.PENDING,
            stage=Stage.PLAN,
        )
        fake_state = BoardState(
            cw_state=CwState(),
            dev_queue=DevQueueStore(tasks=[task]),
            clients={},
            config=OrchestratorConfig(),
            now=datetime(2026, 6, 14, 12, 0, 0, tzinfo=UTC),
        )

        def _fake_load_board_state(
            *, client_filter: str | None = None, detail: bool = False
        ) -> BoardState:
            return fake_state

        monkeypatch.setattr(board_module, "_load_board_state", _fake_load_board_state)
        runner = CliRunner()
        result = runner.invoke(main, ["board", "--once"])
        assert result.exit_code == 0
        assert "MW-500" in result.output

    def test_board_invokes_run_board(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """board command delegates to run_board."""
        from cw.cli.maintenance import _board as cli_module

        called: list[dict[str, object]] = []
        monkeypatch.setattr(cli_module, "run_board", lambda **kw: called.append(kw))
        runner = CliRunner()
        result = runner.invoke(main, ["board", "--once"])
        assert result.exit_code == 0
        assert called
        assert called[0]["once"] is True


# ---------------------------------------------------------------------------
# cw queue peek CLI
# ---------------------------------------------------------------------------

_QUEUE_PEEK_SAMPLE_ROWS = [
    {
        "ticket": 143,
        "session": "abc123456789",
        "client": "test-client",
        "attempts": 1,
        "age_min": 12.5,
        "idle_min": 2.1,
        "stage": None,
        "status": None,
        "pr": None,
        "pr_state": None,
        "recommend": "WAIT",
        "reason": "age 12min — early/healthy",
    }
]


class TestQueuePeekCli:
    def test_table_output_calls_print_table(self) -> None:
        """Default (no --json) routes through print_table."""
        _rows = _QUEUE_PEEK_SAMPLE_ROWS
        with (
            patch("cw.queue_peek.build_peek_rows", return_value=_rows),
            patch("cw.queue_peek.print_table") as mock_print,
        ):
            result = CliRunner().invoke(main, ["queue", "peek"])
        assert result.exit_code == 0
        mock_print.assert_called_once_with(_rows)

    def test_json_flag_emits_json(self) -> None:
        """--json flag emits JSON to stdout instead of calling print_table."""
        _rows = _QUEUE_PEEK_SAMPLE_ROWS
        with (
            patch("cw.queue_peek.build_peek_rows", return_value=_rows),
            patch("cw.queue_peek.print_table") as mock_print,
        ):
            result = CliRunner().invoke(main, ["queue", "peek", "--json"])
        assert result.exit_code == 0
        mock_print.assert_not_called()
        parsed = json.loads(result.output)
        assert parsed[0]["ticket"] == 143

    def test_client_filter_passed_through(self) -> None:
        """--client option is forwarded to build_peek_rows."""
        with (
            patch("cw.queue_peek.build_peek_rows", return_value=[]) as mock_build,
            patch("cw.queue_peek.print_table"),
        ):
            result = CliRunner().invoke(main, ["queue", "peek", "--client", "myorg"])
        assert result.exit_code == 0
        mock_build.assert_called_once()
        call_client = mock_build.call_args[0][0]
        assert call_client == "myorg"


class TestSprintPlanCli:
    def test_writes_a_plan_file_and_prints_a_summary(self, tmp_path: Path) -> None:
        _write_project_config_yaml(tmp_path, CONFIG_YAML)
        (tmp_path / "rfc.md").write_text(MINIMAL_RFC, encoding="utf-8")
        out_file = tmp_path / "plan.json"

        result = CliRunner().invoke(
            main,
            [
                "sprint",
                "plan",
                "rfc.md",
                "--out",
                str(out_file),
                "--root",
                str(tmp_path),
                "--version",
                "1.20.0",
            ],
        )

        assert result.exit_code == 0, result.output
        assert out_file.exists()
        expected = _plan()
        written = BuildoutPlan.model_validate_json(out_file.read_text(encoding="utf-8"))
        assert written == expected
        assert "Milestone:" in result.output
        assert "Epics: 1  Tickets: 2" in result.output

    def test_reports_a_contract_violation_as_a_clean_cli_error(
        self, tmp_path: Path
    ) -> None:
        _write_project_config_yaml(tmp_path, CONFIG_YAML)
        bad_rfc = MINIMAL_RFC.replace("## Tickets", "## NotTickets")
        (tmp_path / "rfc.md").write_text(bad_rfc, encoding="utf-8")

        result = CliRunner().invoke(
            main,
            [
                "sprint",
                "plan",
                "rfc.md",
                "--out",
                str(tmp_path / "plan.json"),
                "--root",
                str(tmp_path),
                "--version",
                "1.20.0",
            ],
        )

        assert result.exit_code != 0
        assert "missing section: ## Tickets" in result.output
        assert "Traceback" not in result.output

    def test_version_override_wins_over_resolve_version(self, tmp_path: Path) -> None:
        """An explicit --version short-circuits _resolve_version entirely — a
        gh call here would mean --version stopped being a real override."""
        _write_project_config_yaml(tmp_path, CONFIG_YAML)
        (tmp_path / "rfc.md").write_text(MINIMAL_RFC, encoding="utf-8")
        out_file = tmp_path / "plan.json"

        with patch(
            "cw.gh.latest_release_tag",
            side_effect=AssertionError("gh should not be called"),
        ):
            result = CliRunner().invoke(
                main,
                [
                    "sprint",
                    "plan",
                    "rfc.md",
                    "--out",
                    str(out_file),
                    "--root",
                    str(tmp_path),
                    "--version",
                    "9.9.9",
                ],
            )

        assert result.exit_code == 0, result.output
        written = BuildoutPlan.model_validate_json(out_file.read_text(encoding="utf-8"))
        assert written.milestone_title.startswith("v9.9.9")


class TestResolveVersion:
    def test_minor_bumps_the_latest_release_tag(self, tmp_path: Path) -> None:
        with patch("cw.gh.latest_release_tag", return_value=("v1.20.0", True)):
            assert _resolve_version(tmp_path) == "1.21.0"

    def test_falls_back_when_the_gh_call_fails(self, tmp_path: Path) -> None:
        with patch("cw.gh.latest_release_tag", return_value=(None, False)):
            assert _resolve_version(tmp_path) == "0.0.0"

    def test_falls_back_on_a_malformed_tag(self, tmp_path: Path) -> None:
        with patch("cw.gh.latest_release_tag", return_value=("not-a-version", True)):
            assert _resolve_version(tmp_path) == "0.0.0"


class TestSprintApplyCli:
    def test_dry_run_makes_no_gh_calls(self, tmp_path: Path) -> None:
        plan = _plan()
        plan_file = tmp_path / "plan.json"
        plan_file.write_text(plan.model_dump_json(), encoding="utf-8")

        with patch(
            "cw.cli.sprint.apply_plan",
            side_effect=AssertionError("apply_plan should not be called"),
        ):
            result = CliRunner().invoke(
                main, ["sprint", "apply", str(plan_file), "--dry-run"]
            )

        assert result.exit_code == 0, result.output
        assert "Would create" in result.output

    def test_prints_partial_progress_on_a_mid_run_failure(self, tmp_path: Path) -> None:
        plan = _plan()
        plan_file = tmp_path / "plan.json"
        plan_file.write_text(plan.model_dump_json(), encoding="utf-8")

        applied = AppliedBuildout(
            milestone_number=5,
            epic_numbers={"I": 6},
            ticket_numbers={"S1": 7},
            created=["epic: Availability-aware holding (inward)"],
            skipped=[],
            backfilled=["I"],
        )

        with patch(
            "cw.cli.sprint.apply_plan",
            side_effect=SprintApplyError("boom: create failed", applied=applied),
        ):
            result = CliRunner().invoke(main, ["sprint", "apply", str(plan_file)])

        assert result.exit_code != 0
        assert "Partial progress before failure" in result.output
        assert "#5" in result.output
        assert "#6" in result.output
        assert "#7" in result.output
        assert "Backfilled children checklist: I" in result.output
        assert "boom: create failed" in result.output
        assert "Traceback" not in result.output

    def test_error_without_partial_state_prints_no_partial_banner(
        self, tmp_path: Path
    ) -> None:
        plan = _plan()
        plan_file = tmp_path / "plan.json"
        plan_file.write_text(plan.model_dump_json(), encoding="utf-8")

        with patch(
            "cw.cli.sprint.apply_plan",
            side_effect=SprintApplyError("milestone lookup failed"),
        ):
            result = CliRunner().invoke(main, ["sprint", "apply", str(plan_file)])

        assert result.exit_code != 0
        assert "Partial progress before failure" not in result.output
        assert "milestone lookup failed" in result.output

    def test_prints_the_created_issue_numbers_on_success(self, tmp_path: Path) -> None:
        plan = _plan()
        plan_file = tmp_path / "plan.json"
        plan_file.write_text(plan.model_dump_json(), encoding="utf-8")

        applied = AppliedBuildout(
            milestone_number=5,
            epic_numbers={"I": 6},
            ticket_numbers={"S1": 7, "A1": 8},
            created=["epic: Availability-aware holding (inward)"],
            skipped=["RFC 0011 S1 — counterparty axis + self-identity"],
        )

        with patch("cw.cli.sprint.apply_plan", return_value=applied):
            result = CliRunner().invoke(main, ["sprint", "apply", str(plan_file)])

        assert result.exit_code == 0, result.output
        assert "#6" in result.output
        assert "#7" in result.output
        assert "#8" in result.output
        assert "Skipped" in result.output


class TestPrintFixedWidthTable:
    """#2232: one fixed-width table printer for every CLI listing.

    ``cw dev-queue tasks`` and ``cw review dispositions`` carried
    byte-identical copies of the header/rule/row triple before this was
    factored out.
    """

    def test_it_renders_a_header_a_rule_and_each_row(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        print_fixed_width_table(["A", "BB"], [4, 6], [["1", "two"], ["3", "four"]])

        header, rule, first, second = capsys.readouterr().out.splitlines()
        assert header == "A     BB    "
        assert rule == "-" * len(header)
        assert first == "1     two   "
        assert second == "3     four  "

    def test_a_row_that_does_not_match_the_columns_raises(self) -> None:
        """A short row would print a misaligned table that still reads as data."""
        with pytest.raises(ValueError, match=r"zip\(\) argument 2 is longer"):
            print_fixed_width_table(["A", "BB"], [4, 6], [["only-one"]])
