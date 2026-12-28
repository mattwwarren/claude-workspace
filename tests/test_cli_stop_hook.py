"""Tests for the #1947 ``cw signal-stop`` <-> ``agent_spawn_stamp`` wiring.

#1646's ``PostToolUse:Agent`` decrement fired at *launch-return* (the
``Async agent launched successfully.`` tool_result), not at subagent
completion -- confirmed by replaying the ``ea2f3d42``/#1902 transcript
(``13:12:05.585Z`` Agent tool_use -> ``13:12:09.513Z`` PostToolUse:Agent ->
``13:12:13.028Z`` turn_duration still reporting
``pendingBackgroundAgentCount: 1``). The stamp balanced back to 0 while the
harness's own turn accounting still considered the subagent pending, so the
phantom sweep's ``unresolved_subagent_spawn`` signal was silently hollow for
every async ``Agent(isolation="worktree")`` spawn.

This file covers the #1947 replacement: ``cw signal-stop`` (not
``PostToolUse:Agent``, which is removed -- see ``tests/test_spawn.py``) now
owns the ``agent_spawn_stamp`` write, driven off the hook payload's own
``background_tasks`` list, which the harness populates from its own
turn-accounting (the same field ``pendingBackgroundAgentCount`` values fed
into the replay). A turn ending with pending background work snapshots the
live count; a turn ending with none clears it. Both writes share
``cw._hook_context._write_cw_context_locked`` with the pre-existing
``agent-spawn-pre`` writer (tested in ``tests/test_cli_agent_spawn_stamp.py``).
"""

from __future__ import annotations

import copy
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, NoReturn
from unittest.mock import Mock

import pytest
from freezegun import freeze_time

from cw._hook_context import _write_cw_context_locked
from cw._lock_guard import held_locks
from cw.auto_dev_result import AutoDevResult
from cw.cli._sentinels import _parse_sentinel_from_transcript
from cw.cli.stop_hook import headless, locked, sentinel
from cw.config import load_state, save_state, state_file
from cw.dev_queue import load_dev_queue, save_dev_queue
from cw.events import read_events
from cw.exceptions import CwError
from cw.models import (
    AGENT_SPAWN_LAST_STAMPED_AT_KEY,
    AGENT_SPAWN_STAMP_KEY,
    AGENT_SPAWN_UNRESOLVED_COUNT_KEY,
    HOOK_CONTEXT_RELATIVE_PATH,
    STAGED_EMIT_RESULT_KEY,
    ClientConfig,
    CompletionReason,
    CwState,
    DevQueueStore,
    LastResultSource,
    OrchestratorEventType,
    QueueItemStatus,
    SessionStatus,
    Stage,
)
from cw.reconcile import _deps, reconcile
from cw.reconcile._shared import SPAWN_GRACE_SECONDS, SentinelRouteOutcome
from tests._clients_yaml import staged_client, write_clients_yaml
from tests._reconcile_helpers import LockProbeDaemon, _stage_complete_payload
from tests._shared.git_repos import conflicting_default_repo, seed_default_repo
from tests._shared.session_seeding import _make_daemon_session, _make_ticket_task
from tests._shared.stop_hook_context import (
    _STAMP_ABSENT,
    _invoke_hook_command,
    _read_stamp,
    _seed_session,
    _stop_payload,
    _write_hook_context_file,
    _write_stop_hook_transcript,
)
from tests._shared.ticket_context import issue_envelope_json
from tests._tool_fakes import FakeGhCli

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw._lock_guard import HeldLock
    from cw.models import Session, TicketTask


def test_signal_stop_defer_snapshots_bg_task_count_to_agent_spawn_stamp(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    """The deferral branch snapshots ``len(background_tasks)`` into the stamp.

    #1947: this is the replacement evidence source for the removed
    ``PostToolUse:Agent`` decrement, which the ``ea2f3d42`` replay showed
    balances to 0 at launch-return rather than subagent completion. The
    Stop hook's own ``background_tasks`` list reflects the harness's live
    turn-accounting (the same field the replay's
    ``pendingBackgroundAgentCount`` came from), so it survives past
    launch-return for as long as the subagent is genuinely still running.
    """
    session = _seed_session(tmp_path)
    assert session.worktree_path is not None
    worktree = session.worktree_path
    _write_hook_context_file(worktree, workspace_path=session.workspace_path)

    # Snapshot session state pre-call -- the deferral path must leave it
    # byte-for-byte unchanged, matching
    # test_signal_stop_defers_when_background_tasks_pending's pattern
    # (tests/test_cli.py:665-731).
    pre_state = load_state()
    pre_target = next(s for s in pre_state.sessions if s.id == session.id)
    pre_snapshot = pre_target.model_dump()

    hook_stdin: dict[str, object] = {
        "session_id": "claude-uuid-bg",
        "cwd": str(worktree),
        "hook_event_name": "Stop",
        "background_tasks": [
            {"id": "task-1", "description": "Fix-loop subagent running"},
            {"id": "task-2", "description": "Second parallel subagent running"},
        ],
    }
    result = _invoke_hook_command("signal-stop", hook_stdin)
    assert result.exit_code == 0, result.output

    post_state = load_state()
    post_target = next(s for s in post_state.sessions if s.id == session.id)
    assert post_target.model_dump() == pre_snapshot

    stamp = _read_stamp(worktree)
    assert stamp[AGENT_SPAWN_UNRESOLVED_COUNT_KEY] == 2
    assert stamp[AGENT_SPAWN_LAST_STAMPED_AT_KEY] is not None


def test_signal_stop_clears_agent_spawn_stamp_when_bg_tasks_drain(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    """A Stop with no pending background_tasks clears a stale nonzero stamp.

    Builds the pre-existing nonzero count by driving a real
    ``agent-spawn-pre`` invocation (not a hand-written stamp value), then
    fires ``signal-stop`` with ``background_tasks`` empty and asserts the
    clear-to-zero write happens on the very next Stop -- this is the fast
    path that reaches past the ``background_tasks`` check even when no
    session in ``state.sessions`` matches (session lookup happens later);
    the write must not depend on that lookup succeeding.
    """
    worktree = tmp_path / "wt-clear"
    worktree.mkdir()
    _write_hook_context_file(worktree)

    pre_result = _invoke_hook_command(
        "agent-spawn-pre",
        {"cwd": str(worktree), "hook_event_name": "PreToolUse", "tool_name": "Agent"},
    )
    assert pre_result.exit_code == 0
    assert _read_stamp(worktree)[AGENT_SPAWN_UNRESOLVED_COUNT_KEY] == 1

    hook_stdin: dict[str, object] = {
        "session_id": "claude-uuid-drain",
        "cwd": str(worktree),
        "hook_event_name": "Stop",
    }
    result = _invoke_hook_command("signal-stop", hook_stdin)
    assert result.exit_code == 0, result.output

    stamp = _read_stamp(worktree)
    assert stamp[AGENT_SPAWN_UNRESOLVED_COUNT_KEY] == 0
    assert stamp[AGENT_SPAWN_LAST_STAMPED_AT_KEY] is not None


def test_signal_stop_clear_logs_when_retiring_a_nonzero_stamp(
    tmp_config_dir: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Clearing a nonzero stamp leaves an audit trail (#1947 review finding).

    The clear write is otherwise silent (same fail-open contract as every
    hook write here), but ``agent_spawn_stamp`` is the sole disk evidence
    gating BLOCKED_ON_USER vs a PENDING revert on the phantom sweep, so a
    transition worth an operator's attention gets a log line.
    """
    worktree = tmp_path / "wt-clear-logged"
    worktree.mkdir()
    _write_hook_context_file(worktree)

    pre_result = _invoke_hook_command(
        "agent-spawn-pre",
        {"cwd": str(worktree), "hook_event_name": "PreToolUse", "tool_name": "Agent"},
    )
    assert pre_result.exit_code == 0
    assert _read_stamp(worktree)[AGENT_SPAWN_UNRESOLVED_COUNT_KEY] == 1

    with caplog.at_level("INFO", logger="cw.cli.stop_hook"):
        result = _invoke_hook_command(
            "signal-stop",
            {
                "session_id": "claude-uuid-drain-logged",
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            },
        )
    assert result.exit_code == 0, result.output
    assert _read_stamp(worktree)[AGENT_SPAWN_UNRESOLVED_COUNT_KEY] == 0
    assert any(
        "agent_spawn_stamp cleared" in record.message for record in caplog.records
    )


def test_signal_stop_clear_does_not_log_when_stamp_already_zero(
    tmp_config_dir: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """No spurious log line on the ordinary, already-resolved fast path.

    A Stop with empty ``background_tasks`` whose stamp is already the resolved
    ``{0, ...}`` shape skips the clear write entirely (#2229); a stamp in any
    other shape still takes it. This asserts the log only fires on an actual
    nonzero-to-zero transition, never merely because a Stop ran.
    """
    worktree = tmp_path / "wt-clear-quiet"
    worktree.mkdir()
    _write_hook_context_file(worktree)
    assert _read_stamp(worktree)[AGENT_SPAWN_UNRESOLVED_COUNT_KEY] == 0

    with caplog.at_level("INFO", logger="cw.cli.stop_hook"):
        result = _invoke_hook_command(
            "signal-stop",
            {
                "session_id": "claude-uuid-drain-quiet",
                "cwd": str(worktree),
                "hook_event_name": "Stop",
            },
        )
    assert result.exit_code == 0, result.output
    assert not any(
        "agent_spawn_stamp cleared" in record.message for record in caplog.records
    )


def test_signal_stop_stamp_write_fails_open_on_lock_contention(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held per-worktree lock must not crash or block signal-stop.

    Mirrors ``test_pre_hook_fails_open_on_lock_exhaustion``
    (``tests/test_cli_agent_spawn_stamp.py``): the stamp write shares the same
    ``_write_cw_context_locked`` primitive and the same bounded, fail-open
    lock contract. Exercised on the deferral (snapshot) branch, which is the
    new write path #1947 adds -- the clear-write shares the same helper so
    is not separately re-tested for lock exhaustion.
    """
    import fcntl

    monkeypatch.setattr(
        "cw._hook_context._LOCK_TIMEOUT_SECS_DEFAULT", 0.05, raising=True
    )

    worktree = tmp_path / "wt-locked"
    worktree.mkdir()
    _write_hook_context_file(worktree)
    lock_path = worktree / ".claude" / "cw-context.json.lock"

    hook_stdin: dict[str, object] = {
        "session_id": "claude-uuid-locked",
        "cwd": str(worktree),
        "hook_event_name": "Stop",
        "background_tasks": [{"id": "task-1", "description": "still running"}],
    }

    with lock_path.open("w") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        result = _invoke_hook_command("signal-stop", hook_stdin)

    assert result.exit_code == 0, result.output
    # The write never landed -- stamp stays at its seeded value (0).
    assert _read_stamp(worktree)[AGENT_SPAWN_UNRESOLVED_COUNT_KEY] == 0


def test_resolve_and_complete_headless_session_completes_on_task_already_terminal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation-proof for #1692: force ``_apply_sentinel_to_task`` to return
    ``routed=False, task_already_terminal=True`` for a valid sentinel and
    assert the session still completes.

    This is the literal "force ``_apply_sentinel_to_task`` to return
    ``routed=False``" mutation the ticket asks for -- RED before the fix
    (``_HeadlessResolution.task_already_terminal`` does not exist and the
    bail returns ``rescued=None`` without completing the session), GREEN
    after. Calls ``_resolve_and_complete_headless_session`` directly rather
    than going through the ``signal-stop`` CLI entrypoint, isolating the
    fix to its exact seam.
    """
    from cw.cli.stop_hook import _resolve_and_complete_headless_session

    home = tmp_path / "fake-home-1692-mut"
    worktree = tmp_path / "worktree-1692-mut"
    worktree.mkdir(parents=True)

    session = _make_daemon_session(
        id="sess-1692-mut",
        worktree_path=worktree,
        surface_ref="sfref-1692-mut",
    )
    state = CwState(sessions=[session])

    claude_session_id = "sfref-1692-mut-uuid"
    payload = _stage_complete_payload()
    payload["ticket_id"] = "1692-mut"
    sentinel_text = (
        "<<<AUTO_DEV_RESULT\n" + json.dumps(payload) + "\nAUTO_DEV_RESULT>>>"
    )
    _write_stop_hook_transcript(home, worktree, claude_session_id, sentinel_text)
    monkeypatch.setattr("cw._util.Path.home", lambda: home)

    monkeypatch.setattr(
        "cw.cli.stop_hook.headless._apply_sentinel_to_task",
        lambda *_args, **_kwargs: SentinelRouteOutcome(
            rescued=False,
            routed=False,
            landed_terminal=False,
            task_already_terminal=True,
        ),
    )

    resolution = _resolve_and_complete_headless_session(
        state,
        session,
        context={},
        cwd_value=str(worktree),
        claude_session_id=claude_session_id,
        ticket_id_value="1692-mut",
        is_headless=True,
        now=datetime(2026, 1, 1, tzinfo=UTC),
    )

    assert resolution.rescued is False
    assert resolution.task_already_terminal is True
    assert session.status == SessionStatus.COMPLETED


def _context_snapshot(worktree: Path) -> tuple[bytes, int, int]:
    """Return ``(bytes, inode, mtime_ns)`` of the worktree's context file.

    ``atomic_write_text`` renames a temp file into place, so any write changes
    the inode -- this observes "the hook wrote nothing" without mocking.
    """
    path = worktree / HOOK_CONTEXT_RELATIVE_PATH
    stat = path.stat()
    return path.read_bytes(), stat.st_ino, stat.st_mtime_ns


def _lock_path(worktree: Path) -> Path:
    """The per-worktree lock ``_context_lock`` opens (with ``"w"``) on entry."""
    return worktree / (str(HOOK_CONTEXT_RELATIVE_PATH) + ".lock")


def test_signal_stop_cheap_exit_on_clear_stamp_touches_nothing_and_completes(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    """#2229: a Stop whose stamp is already ``{0, None}`` takes no lock and
    rewrites nothing -- and still runs the completion path behind it.

    ADR-0003: "the Stop path still completes". The skip sits in front of the
    session lookup, so a session that is ACTIVE must still land COMPLETED and
    emit exactly one ``SESSION_COMPLETED``; a skip that short-circuited the
    function would show up here as a session left ACTIVE.
    """
    session = _seed_session(tmp_path)
    assert session.worktree_path is not None
    worktree = session.worktree_path
    _write_hook_context_file(worktree, workspace_path=session.workspace_path)
    before = _context_snapshot(worktree)
    assert not _lock_path(worktree).exists()

    result = _invoke_hook_command("signal-stop", _stop_payload(worktree))

    assert result.exit_code == 0, result.output
    assert _context_snapshot(worktree) == before
    assert not _lock_path(worktree).exists()
    updated = next(s for s in load_state().sessions if s.id == session.id)
    assert updated.status == SessionStatus.COMPLETED
    events = read_events(
        consumer="test-2229-cheap-exit",
        event_types=[OrchestratorEventType.SESSION_COMPLETED],
    )
    assert [e.payload.get("session_id") for e in events] == [session.id]


@pytest.mark.parametrize(
    "stamp",
    [
        pytest.param(_STAMP_ABSENT, id="absent-key"),
        pytest.param([], id="non-dict-list"),
        pytest.param({}, id="dict-without-count"),
        pytest.param({AGENT_SPAWN_UNRESOLVED_COUNT_KEY: "0"}, id="str-count"),
        pytest.param({AGENT_SPAWN_UNRESOLVED_COUNT_KEY: False}, id="bool-count"),
        pytest.param({AGENT_SPAWN_UNRESOLVED_COUNT_KEY: -1}, id="negative-count"),
        pytest.param({AGENT_SPAWN_UNRESOLVED_COUNT_KEY: 2}, id="positive-count"),
    ],
)
def test_signal_stop_still_writes_when_stamp_is_not_the_resolved_shape(
    tmp_config_dir: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    stamp: object,
) -> None:
    """#2229: only an exact ``{unresolved_count: 0}`` dict skips the clear.

    Every other shape -- absent, non-dict, missing/str/bool/negative count, or
    a live nonzero count -- still takes the locked clear and is normalized to
    ``{0, <timestamp>}``. Pins the edge cases so the skip cannot over-reach.
    """
    worktree = tmp_path / "wt-shape"
    worktree.mkdir()
    _write_hook_context_file(worktree, stamp=stamp)

    with caplog.at_level("INFO", logger="cw.cli.stop_hook"):
        result = _invoke_hook_command("signal-stop", _stop_payload(worktree))

    assert result.exit_code == 0, result.output
    normalized = _read_stamp(worktree)
    assert normalized[AGENT_SPAWN_UNRESOLVED_COUNT_KEY] == 0
    assert isinstance(normalized[AGENT_SPAWN_LAST_STAMPED_AT_KEY], str)
    logged = [r.getMessage() for r in caplog.records]
    if stamp == {AGENT_SPAWN_UNRESOLVED_COUNT_KEY: 2}:
        assert any("unresolved_count 2 -> 0" in line for line in logged)


def test_signal_stop_clear_reads_fresh_under_lock_after_concurrent_increment(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#2229: the write arm re-reads the file under the lock, never the
    pre-lock ``context``.

    Simulates an ``agent-spawn-pre`` landing between Stop's unlocked read and
    its locked read-modify-write by bumping the count to 2 just before the
    real writer runs. The clear must observe that 2 (log ``2 -> 0``); reusing
    the stale pre-lock context would be a lost-update bug. This is the guard
    against ever memoizing the read-modify-write's read.
    """
    from cw.cli.stop_hook import command

    worktree = tmp_path / "wt-fresh"
    worktree.mkdir()
    _write_hook_context_file(worktree, stamp={AGENT_SPAWN_UNRESOLVED_COUNT_KEY: 1})
    context_path = worktree / HOOK_CONTEXT_RELATIVE_PATH

    def _bump_then_write(
        cwd_value: str, mutate_fn: Callable[[dict[str, object]], dict[str, object]]
    ) -> bool:
        raw = json.loads(context_path.read_text(encoding="utf-8"))
        raw[AGENT_SPAWN_STAMP_KEY] = {AGENT_SPAWN_UNRESOLVED_COUNT_KEY: 2}
        context_path.write_text(json.dumps(raw), encoding="utf-8")
        return _write_cw_context_locked(cwd_value, mutate_fn)

    monkeypatch.setattr(command, "_write_cw_context_locked", _bump_then_write)

    with caplog.at_level("INFO", logger="cw.cli.stop_hook"):
        result = _invoke_hook_command("signal-stop", _stop_payload(worktree))

    assert result.exit_code == 0, result.output
    assert _read_stamp(worktree)[AGENT_SPAWN_UNRESOLVED_COUNT_KEY] == 0
    assert any("unresolved_count 2 -> 0" in r.getMessage() for r in caplog.records)


def test_signal_stop_skip_arm_does_not_clobber_a_concurrent_increment(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2229: the skip arm writes nothing, so it cannot lose an increment.

    The unlocked pre-lock read is stale (it saw ``{0}``) while an
    ``agent-spawn-pre`` had already raised the count to 1 on disk. Skipping is
    linearizable -- "this Stop cleared first, then the spawn incremented" --
    so the file must be left exactly as it is: same bytes, same inode, no lock
    taken.
    """
    from cw.cli.stop_hook import payload

    worktree = tmp_path / "wt-stale-zero"
    worktree.mkdir()
    _write_hook_context_file(
        worktree,
        stamp={
            AGENT_SPAWN_UNRESOLVED_COUNT_KEY: 1,
            AGENT_SPAWN_LAST_STAMPED_AT_KEY: "2026-01-01T00:00:00+00:00",
        },
    )
    on_disk = _context_snapshot(worktree)
    stale = json.loads(on_disk[0])
    stale[AGENT_SPAWN_STAMP_KEY] = {
        AGENT_SPAWN_UNRESOLVED_COUNT_KEY: 0,
        AGENT_SPAWN_LAST_STAMPED_AT_KEY: None,
    }
    monkeypatch.setattr(payload, "_read_cw_context", lambda _cwd: stale)

    result = _invoke_hook_command("signal-stop", _stop_payload(worktree))

    assert result.exit_code == 0, result.output
    assert _read_stamp(worktree)[AGENT_SPAWN_UNRESOLVED_COUNT_KEY] == 1
    assert _context_snapshot(worktree) == on_disk
    assert not _lock_path(worktree).exists()


def test_signal_stop_deferral_touches_no_session_state_and_refreshes_stamp(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0003 line 3 (#2229): a deferral turn writes no session state, runs
    before the idempotency check, and keeps refreshing ``last_stamped_at``.

    The session is already COMPLETED -- were idempotency checked first, the
    hook would return before writing the snapshot. ``sessions_lock`` is
    replaced by a stub that raises, so any locked state I/O on the deferral
    path fails the exit-code assertion. Since #4034 the deferral makes exactly
    one lockless ``load_state`` read per turn (the origin lookup for the
    early-return record); it is counted, and the session is left unchanged.
    Two turns with the same
    ``background_tasks`` at different times pin that the unchanged-count
    snapshot is deliberately NOT skipped: ``last_stamped_at`` bounds the #2012
    distress-suppression deadline while the count is above zero.
    """
    session = _seed_session(tmp_path)
    assert session.worktree_path is not None
    worktree = session.worktree_path
    state = load_state()
    next(
        s for s in state.sessions if s.id == session.id
    ).status = SessionStatus.COMPLETED
    save_state(state)
    _write_hook_context_file(worktree, workspace_path=session.workspace_path)
    before = next(s for s in load_state().sessions if s.id == session.id).model_dump()

    def _no_state_io(*_args: object, **_kwargs: object) -> object:
        msg = "the deferral path must not touch session state"
        raise AssertionError(msg)

    reads: list[None] = []
    real_load_state = load_state

    def _counting_load_state() -> CwState:
        reads.append(None)
        return real_load_state()

    monkeypatch.setattr("cw.cli.stop_hook.locked.load_state", _counting_load_state)
    monkeypatch.setattr("cw.cli.stop_hook.locked.sessions_lock", _no_state_io)
    tasks = [{"id": "task-1", "description": "still running"}]
    stamps = []
    for frozen in ("2026-03-01T12:00:00+00:00", "2026-03-01T12:00:05+00:00"):
        with freeze_time(frozen):
            result = _invoke_hook_command(
                "signal-stop", _stop_payload(worktree, background_tasks=tasks)
            )
        assert result.exit_code == 0, result.output
        stamps.append(_read_stamp(worktree))

    assert [s[AGENT_SPAWN_UNRESOLVED_COUNT_KEY] for s in stamps] == [1, 1]
    assert [s[AGENT_SPAWN_LAST_STAMPED_AT_KEY] for s in stamps] == [
        "2026-03-01T12:00:00+00:00",
        "2026-03-01T12:00:05+00:00",
    ]
    assert len(reads) == 2
    after = next(s for s in load_state().sessions if s.id == session.id).model_dump()
    assert after == before


@pytest.mark.parametrize(
    "terminal",
    [SessionStatus.COMPLETED, SessionStatus.IDLE, SessionStatus.TIMED_OUT],
)
def test_signal_stop_terminal_session_is_noop_and_leaves_clear_stamp_untouched(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal: SessionStatus,
) -> None:
    """ADR-0003 line 2 (#2229): COMPLETED, IDLE and TIMED_OUT sessions are no-ops.

    A clear-stamp context is left byte-identical and same-inode (the file
    assertion is what the old unconditional clear write violated); session
    state is unchanged, no ``SESSION_COMPLETED`` is emitted, and the native
    daemon is never touched. TIMED_OUT had no test before.
    """
    session = _seed_session(tmp_path)
    assert session.worktree_path is not None
    worktree = session.worktree_path
    state = load_state()
    next(s for s in state.sessions if s.id == session.id).status = terminal
    save_state(state)
    _write_hook_context_file(worktree, workspace_path=session.workspace_path)
    ctx_before = _context_snapshot(worktree)
    sess_before = next(s for s in load_state().sessions if s.id == session.id)

    def _no_daemon() -> object:
        msg = "a terminal session must never reach the native daemon"
        raise AssertionError(msg)

    monkeypatch.setattr("cw.cli.stop_hook.command.get_native_daemon_client", _no_daemon)

    result = _invoke_hook_command("signal-stop", _stop_payload(worktree))

    assert result.exit_code == 0, result.output
    sess_after = next(s for s in load_state().sessions if s.id == session.id)
    assert sess_after.model_dump() == sess_before.model_dump()
    assert _context_snapshot(worktree) == ctx_before
    events = read_events(
        consumer="test-2229-terminal-noop",
        event_types=[OrchestratorEventType.SESSION_COMPLETED],
    )
    assert not any(e.payload.get("session_id") == session.id for e in events)


def test_stops_native_bg_session_on_daemon_origin_with_sessions_lock_free(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1232: signal-stop's ``daemon.stop()`` runs after ``sessions_lock`` releases.

    Sibling of ``tests/test_cli.py::TestSignalStop::
    test_stops_native_bg_session_on_daemon_origin``. The payload's Claude
    session id starts with the seeded ``surface_ref`` so the stale-hook guard
    accepts it; the probe then records the lock state at the stop and that
    the COMPLETED stamp was already persisted.
    """
    session = _seed_session(tmp_path)
    assert session.worktree_path is not None
    worktree = session.worktree_path
    daemon = LockProbeDaemon()
    surface_ref = daemon.spawn_bg(cwd=worktree, prompt="seed")
    state = load_state()
    next(s for s in state.sessions if s.id == session.id).surface_ref = surface_ref
    save_state(state)
    _write_hook_context_file(worktree, workspace_path=session.workspace_path)
    monkeypatch.setattr(
        "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
    )

    result = _invoke_hook_command(
        "signal-stop",
        _stop_payload(worktree, session_id=f"{surface_ref}-full-uuid"),
    )

    assert result.exit_code == 0, result.output
    assert daemon.stop_calls == [surface_ref]
    assert daemon.probes == [("free", {session.id: SessionStatus.COMPLETED})]


@pytest.mark.parametrize(
    ("nested_cwd", "expected_scans"),
    [
        pytest.param(False, 1, id="cwd-equals-worktree-path"),
        pytest.param(True, 2, id="cwd-differs-799-fallback"),
    ],
)
def test_parse_headless_sentinel_scans_transcript_once_when_cwd_is_worktree_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    nested_cwd: bool,
    expected_scans: int,
) -> None:
    """#2229: the #799 ``worktree_path`` fallback rescans only a different dir.

    When the hook ``cwd`` equals ``session.worktree_path`` the fallback would
    re-read a byte-identical transcript, so it is skipped. When they differ
    (EnterWorktree shifted the cwd) the fallback still runs -- pinned end to
    end by ``tests/test_cli.py`` ``..._finds_sentinel_via_worktree_path_
    fallback``. No transcript exists on disk, so every scan returns ``None``.
    """
    from cw.cli import stop_hook

    worktree = tmp_path / "wt-scan"
    session = _make_daemon_session(worktree_path=worktree)
    cwd_value = str(worktree / "nested") if nested_cwd else str(worktree)
    monkeypatch.setattr("cw._util.Path.home", lambda: tmp_path / "home")
    scanned: list[str] = []
    scanned_tickets: list[str | None] = []

    def _counting_scan(
        cwd: str, claude_session_id: str | None, *, ticket_id: str | None = None
    ) -> object:
        scanned.append(cwd)
        scanned_tickets.append(ticket_id)
        return _parse_sentinel_from_transcript(
            cwd, claude_session_id, ticket_id=ticket_id
        )

    monkeypatch.setattr(sentinel, "_parse_sentinel_from_transcript", _counting_scan)
    # #2566: the parse is parse-only -- no git, so no scope verification.
    monkeypatch.setattr(sentinel, "reconcile_result_scope", _never_called)

    parsed = stop_hook._parse_headless_sentinel(
        session, cwd_value, "uuid-2229", "ticket-2229"
    )

    assert parsed is None
    assert len(scanned) == expected_scans
    # #2515: the hook's own ticket identity reaches every scan, so the
    # worktree_path fallback never depends on a cw-context.json in that dir.
    assert scanned_tickets == ["ticket-2229"] * expected_scans
    assert scanned[0] == cwd_value
    if nested_cwd:
        assert scanned[1] == str(worktree)


# ---------------------------------------------------------------------------
# #2566: headless scope verification (git) runs before sessions_lock
# ---------------------------------------------------------------------------

_CSID_2566 = "claude-uuid-2566"
# ``_write_hook_context_file`` hardcodes ``ticket_id="940"``; the transcript
# sentinel must carry the same identity (#2515) for the parse to accept it.
_TICKET_2566 = "940"
_SELF_REPORTED_FILES = 3
_SELF_REPORTED_LINES = 55
_CORRECTED_FILES = 7
_CORRECTED_LINES = 777
_PINNED_LOGGER = "cw.cli.stop_hook"


def _never_called(*_args: object, **_kwargs: object) -> NoReturn:
    """A stub for a callee the test proves is never reached.

    Raises ``AssertionError`` -- never ``OSError``/``ValueError`` -- so the
    pre-lock gate's ``except (OSError, ValueError, CwError)`` cannot swallow it
    and leave the assertion vacuous (Decision D5).
    """
    msg = "this callee must not run on this path"
    raise AssertionError(msg)


def _sentinel_payload_2566(ticket_id: str = _TICKET_2566) -> dict[str, object]:
    payload: dict[str, object] = _stage_complete_payload()
    payload["ticket_id"] = ticket_id
    return payload


def _seed_headless_scope_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    last_result: dict[str, object] | None = None,
    status: SessionStatus = SessionStatus.ACTIVE,
) -> Session:
    """Seed a headless Stop case: persisted session, context, transcript sentinel.

    Builds on :func:`_seed_session` (``sess940g``, ``surface_ref=None`` so the
    stale-hook guard never drops the hook) and writes a ``headless=True``
    ``cw-context.json`` plus a transcript holding a valid ``stage_complete``
    sentinel for :data:`_CSID_2566` under the session's worktree project dir.
    ``last_result`` seeds an already-emitted (``EMIT_CLI``) result. Returns the
    session as persisted. Deliberately module-local (Decision D4a): the
    ``tests/test_cli.py`` scope-guard helper drives real git repos instead.
    """
    seeded = _seed_session(tmp_path)
    state = load_state()
    session = next(s for s in state.sessions if s.id == seeded.id)
    session.status = status
    if last_result is not None:
        session.last_result = last_result
        session.last_result_source = LastResultSource.EMIT_CLI
    save_state(state)
    assert session.worktree_path is not None
    _write_hook_context_file(
        session.worktree_path, workspace_path=session.workspace_path, headless=True
    )
    home = tmp_path / "home-2566"
    frame = (
        "<<<AUTO_DEV_RESULT\n"
        + json.dumps(_sentinel_payload_2566())
        + "\nAUTO_DEV_RESULT>>>"
    )
    _write_stop_hook_transcript(home, session.worktree_path, _CSID_2566, frame)
    monkeypatch.setattr("cw._util.Path.home", lambda: home)
    return session


def _correcting_scope(
    calls: list[Path | None],
) -> Callable[..., AutoDevResult]:
    """A ``reconcile_result_scope`` stand-in that records and corrects scope."""

    def _correct(
        result: AutoDevResult, *, worktree_path: Path | None, default_branch: str
    ) -> AutoDevResult:
        calls.append(worktree_path)
        scope = result.scope.model_copy(
            update={"files": _CORRECTED_FILES, "lines_actual": _CORRECTED_LINES}
        )
        return result.model_copy(update={"scope": scope})

    return _correct


def _prepare(
    session: Session,
    *,
    headless_context: bool = True,
    cwd_value: str | None = None,
    cw_session_id: str | None = None,
    claude_session_id: object = _CSID_2566,
) -> sentinel._PreparedSentinel | None:
    """Call ``locked._prepare_sentinel_before_lock`` for a seeded case."""
    return locked._prepare_sentinel_before_lock(
        {"headless": headless_context},
        cwd_value=cwd_value or str(session.worktree_path),
        cw_session_id=cw_session_id or session.id,
        claude_session_id=claude_session_id,
        ticket_id_value=_TICKET_2566,
    )


def _reload(session_id: str) -> Session:
    return next(s for s in load_state().sessions if s.id == session_id)


def test_signal_stop_headless_parse_and_scope_run_outside_sessions_lock(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2566: the transcript parse, client-config read and scope git all run
    with no lock held, each exactly once, and the sentinel still lands.

    Before the fix all three ran inside ``sessions_lock`` (and the scope git
    tripped the suite's lock-invariant harness at teardown).
    """
    session = _seed_headless_scope_case(tmp_path, monkeypatch)
    assert session.worktree_path is not None
    held: dict[str, list[tuple[HeldLock, ...]]] = {}

    def _recording(name: str, real: Callable[..., object]) -> Callable[..., object]:
        def _wrapper(*args: object, **kwargs: object) -> object:
            held.setdefault(name, []).append(held_locks())
            return real(*args, **kwargs)

        return _wrapper

    recorded = (
        "_parse_sentinel_from_transcript",
        "resolve_scope_guard_default_branch",
        "reconcile_result_scope",
    )
    for name in recorded:
        monkeypatch.setattr(sentinel, name, _recording(name, getattr(sentinel, name)))

    result = _invoke_hook_command(
        "signal-stop", _stop_payload(session.worktree_path, session_id=_CSID_2566)
    )

    assert result.exit_code == 0, result.output
    assert held == {name: [()] for name in recorded}
    updated = _reload(session.id)
    assert updated.status == SessionStatus.COMPLETED
    assert updated.last_result_source == LastResultSource.STOP_HOOK_HARVEST


def test_signal_stop_scope_correction_still_lands_through_prepared_sentinel(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2566: the pre-lock scope correction is what ``last_result`` persists."""
    session = _seed_headless_scope_case(tmp_path, monkeypatch)
    assert session.worktree_path is not None
    scope_calls: list[Path | None] = []
    monkeypatch.setattr(
        sentinel, "reconcile_result_scope", _correcting_scope(scope_calls)
    )

    result = _invoke_hook_command(
        "signal-stop", _stop_payload(session.worktree_path, session_id=_CSID_2566)
    )

    assert result.exit_code == 0, result.output
    assert scope_calls == [session.worktree_path]
    updated = _reload(session.id)
    assert updated.last_result is not None
    assert updated.last_result["scope"]["files"] == _CORRECTED_FILES
    assert updated.last_result["scope"]["lines_actual"] == _CORRECTED_LINES


@pytest.mark.parametrize(
    ("headless_context", "cw_session_id", "status", "emitted"),
    [
        pytest.param(
            False,
            None,
            SessionStatus.ACTIVE,
            False,
            id="non-headless-context",
        ),
        pytest.param(
            True,
            "sess-missing",
            SessionStatus.ACTIVE,
            False,
            id="session-missing",
        ),
        pytest.param(
            True,
            None,
            SessionStatus.COMPLETED,
            False,
            id="completed",
        ),
        pytest.param(
            True,
            None,
            SessionStatus.IDLE,
            False,
            id="idle",
        ),
        pytest.param(
            True,
            None,
            SessionStatus.TIMED_OUT,
            False,
            id="timed-out",
        ),
        pytest.param(
            True,
            None,
            SessionStatus.ACTIVE,
            True,
            id="emitted-terminal-last-result",
        ),
    ],
)
def test_prepare_sentinel_before_lock_skips(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    headless_context: bool,
    cw_session_id: str | None,
    status: SessionStatus,
    emitted: bool,
) -> None:
    """#2566: the pre-lock gate prepares nothing when the in-lock path would
    not parse the transcript (or not reach the headless resolution at all).

    A reconstructable emitted ``last_result`` takes the in-lock #536
    emit-precedence path, so it needs no transcript parse either.
    """
    session = _seed_headless_scope_case(
        tmp_path,
        monkeypatch,
        last_result=_sentinel_payload_2566() if emitted else None,
        status=status,
    )
    monkeypatch.setattr(locked, "_prepare_headless_sentinel", _never_called)
    if not headless_context:
        # The cheapest check runs first: a non-headless Stop reads no state.
        monkeypatch.setattr(locked, "load_state", _never_called)

    prepared = _prepare(
        session, headless_context=headless_context, cw_session_id=cw_session_id
    )

    assert prepared is None


def test_prepare_sentinel_before_lock_prepares_when_emitted_result_unreconstructable(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decision D2: an emitted-but-unreconstructable ``last_result`` falls back
    in-lock to the transcript parse, so the gate prepares (and scope-verifies)
    that parse instead of skipping it."""
    session = _seed_headless_scope_case(
        tmp_path, monkeypatch, last_result={"status": "not-a-real-status"}
    )
    real_prepare = sentinel._prepare_headless_sentinel
    prepare_calls: list[object] = []

    def _counting_prepare(
        snapshot: Session, cwd: str, claude_session_id: object, ticket_id: object
    ) -> object:
        prepare_calls.append((snapshot, cwd, claude_session_id, ticket_id))
        return real_prepare(snapshot, cwd, claude_session_id, ticket_id)

    monkeypatch.setattr(locked, "_prepare_headless_sentinel", _counting_prepare)
    scope_calls: list[Path | None] = []
    monkeypatch.setattr(
        sentinel, "reconcile_result_scope", _correcting_scope(scope_calls)
    )

    prepared = _prepare(session)

    assert len(prepare_calls) == 1
    assert prepared is not None
    assert isinstance(prepared.sentinel, AutoDevResult)
    assert prepared.sentinel.ticket_id == _TICKET_2566
    assert prepared.sentinel.scope.files == _CORRECTED_FILES
    assert prepared.sentinel.scope.lines_actual == _CORRECTED_LINES
    assert scope_calls == [session.worktree_path]


def test_prepare_sentinel_before_lock_returns_prepared_sentinel(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2566: a found sentinel comes back scope-corrected; a miss comes back as
    a prepared ``None`` -- distinct from "not prepared" (a bare ``None``).

    The hook cwd is a nested dir, so only the #799 fallback -- which scans the
    snapshot's ``worktree_path`` -- finds the transcript.
    """
    session = _seed_headless_scope_case(tmp_path, monkeypatch)
    assert session.worktree_path is not None
    scope_calls: list[Path | None] = []
    monkeypatch.setattr(
        sentinel, "reconcile_result_scope", _correcting_scope(scope_calls)
    )
    nested_cwd = str(session.worktree_path / "nested")

    found = _prepare(session, cwd_value=nested_cwd)
    missing = _prepare(
        session, cwd_value=nested_cwd, claude_session_id="claude-uuid-absent"
    )

    assert found is not None
    assert isinstance(found.sentinel, AutoDevResult)
    assert found.sentinel.scope.files == _CORRECTED_FILES
    assert found.sentinel.scope.lines_actual == _CORRECTED_LINES
    assert scope_calls == [session.worktree_path]
    assert missing is not None
    assert missing == sentinel._PreparedSentinel(sentinel=None)


@pytest.mark.parametrize("failure", ["corrupt-sessions-json", "load-state-oserror"])
def test_prepare_sentinel_before_lock_snapshot_failure_fails_open(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    """Decision D7: an unreadable lockless snapshot is never trusted and never
    raises -- the gate returns "not prepared" and logs a WARNING with the
    traceback, leaving the in-lock path to parse without scope verification."""
    if failure == "corrupt-sessions-json":
        path = state_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
    else:

        def _unreadable() -> NoReturn:
            msg = "sessions.json unreadable"
            raise OSError(msg)

        monkeypatch.setattr(locked, "load_state", _unreadable)
    monkeypatch.setattr(locked, "_prepare_headless_sentinel", _never_called)

    with caplog.at_level(logging.WARNING, logger=_PINNED_LOGGER):
        prepared = locked._prepare_sentinel_before_lock(
            {"headless": True},
            cwd_value=str(tmp_path),
            cw_session_id="sess-2566-snap",
            claude_session_id=_CSID_2566,
            ticket_id_value=_TICKET_2566,
        )

    assert prepared is None
    records = [
        r
        for r in caplog.records
        if r.getMessage().startswith(
            "session=sess-2566-snap pre-lock session snapshot failed"
        )
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].name == _PINNED_LOGGER
    assert records[0].exc_info is not None


def test_signal_stop_snapshot_failure_still_harvests_sentinel(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Decision D7 end to end: with the pre-lock snapshot unreadable the hook
    still harvests the sentinel -- with its self-reported scope, uncorrected,
    because the in-lock fallback parse never runs git."""
    session = _seed_headless_scope_case(tmp_path, monkeypatch)
    assert session.worktree_path is not None

    def _fail_pre_lock() -> CwState:
        if held_locks() == ():
            msg = "pre-lock sessions.json read failed"
            raise OSError(msg)
        return load_state()

    monkeypatch.setattr(locked, "load_state", _fail_pre_lock)
    scope_calls: list[Path | None] = []
    monkeypatch.setattr(
        sentinel, "reconcile_result_scope", _correcting_scope(scope_calls)
    )

    with caplog.at_level(logging.WARNING, logger=_PINNED_LOGGER):
        result = _invoke_hook_command(
            "signal-stop", _stop_payload(session.worktree_path, session_id=_CSID_2566)
        )

    assert result.exit_code == 0, result.output
    assert scope_calls == []
    updated = _reload(session.id)
    assert updated.status == SessionStatus.COMPLETED
    assert updated.last_result_source == LastResultSource.STOP_HOOK_HARVEST
    assert updated.last_result is not None
    assert updated.last_result["scope"]["files"] == _SELF_REPORTED_FILES
    assert updated.last_result["scope"]["lines_actual"] == _SELF_REPORTED_LINES
    messages = [r.getMessage() for r in caplog.records]
    assert any("pre-lock session snapshot failed" in m for m in messages)
    assert any("no pre-lock sentinel" in m for m in messages)


def test_resolve_headless_sentinel_prepared_is_authoritative(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2566: a prepared value is used as-is -- the in-lock chooser never
    rescans, even when a sentinel has since landed on disk."""
    session = _seed_headless_scope_case(tmp_path, monkeypatch)
    monkeypatch.setattr(sentinel, "_parse_sentinel_from_transcript", _never_called)
    prepared_result = AutoDevResult.model_validate(_sentinel_payload_2566())
    args = (session, str(session.worktree_path), _CSID_2566, _TICKET_2566)

    chosen = sentinel._resolve_headless_sentinel(
        sentinel._PreparedSentinel(prepared_result), *args
    )
    chosen_none = sentinel._resolve_headless_sentinel(
        sentinel._PreparedSentinel(None), *args
    )

    assert chosen is prepared_result
    assert chosen_none is None


def test_resolve_headless_sentinel_without_prepared_parses_without_git(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#2566: with nothing prepared the in-lock chooser parses the transcript
    (never losing the sentinel) but runs no git, and says so."""
    session = _seed_headless_scope_case(tmp_path, monkeypatch)
    monkeypatch.setattr(sentinel, "reconcile_result_scope", _never_called)

    with caplog.at_level(logging.WARNING, logger=_PINNED_LOGGER):
        parsed = sentinel._resolve_headless_sentinel(
            None, session, str(session.worktree_path), _CSID_2566, _TICKET_2566
        )

    assert isinstance(parsed, AutoDevResult)
    assert parsed.scope.files == _SELF_REPORTED_FILES
    assert parsed.scope.lines_actual == _SELF_REPORTED_LINES
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "no pre-lock sentinel" in m and "without scope verification" in m
        for m in warnings
    )


def test_resolve_and_complete_headless_session_prepared_none_defers_on_late_sentinel(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2566 late-sentinel window: a sentinel landing after the pre-lock parse
    (prepared ``None``) is treated as "no sentinel yet" -- the hook defers and
    the next Stop picks it up (ADR-0003)."""
    seeded = _seed_headless_scope_case(tmp_path, monkeypatch)
    state = load_state()
    session = next(s for s in state.sessions if s.id == seeded.id)
    monkeypatch.setattr(headless, "_apply_sentinel_to_task", _never_called)

    resolution = headless._resolve_and_complete_headless_session(
        state,
        session,
        context={},
        cwd_value=str(session.worktree_path),
        claude_session_id=_CSID_2566,
        ticket_id_value=_TICKET_2566,
        is_headless=True,
        now=datetime(2026, 1, 1, tzinfo=UTC),
        prepared=sentinel._PreparedSentinel(None),
    )

    assert resolution.rescued is None
    assert session.status == SessionStatus.ACTIVE
    assert _reload(session.id).status == SessionStatus.ACTIVE


def test_resolve_and_complete_headless_session_emitted_terminal_ignores_prepared(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2566: a session that gained an emitted terminal result before the lock
    takes the #536 emit-precedence path; the prepared transcript value is
    ignored and never harvested over ``last_result``."""
    seeded = _seed_headless_scope_case(
        tmp_path, monkeypatch, last_result=_sentinel_payload_2566()
    )
    state = load_state()
    session = next(s for s in state.sessions if s.id == seeded.id)
    emitted_before = copy.deepcopy(session.last_result)
    prepared = sentinel._PreparedSentinel(
        AutoDevResult.model_validate(_sentinel_payload_2566("other-2566"))
    )
    routed: list[object] = []

    def _route(
        _ticket_id: str,
        _session: Session,
        parsed: object,
        *,
        accumulate_usage: object = None,
    ) -> SentinelRouteOutcome:
        routed.append(parsed)
        return SentinelRouteOutcome(
            rescued=False,
            routed=True,
            landed_terminal=False,
            task_already_terminal=False,
        )

    monkeypatch.setattr(headless, "_apply_sentinel_to_task", _route)
    monkeypatch.setattr(headless, "_harvest_last_result_through_door", _never_called)

    resolution = headless._resolve_and_complete_headless_session(
        state,
        session,
        context={},
        cwd_value=str(session.worktree_path),
        claude_session_id=_CSID_2566,
        ticket_id_value=_TICKET_2566,
        is_headless=True,
        now=datetime(2026, 1, 1, tzinfo=UTC),
        prepared=prepared,
    )

    assert resolution.rescued is False
    assert len(routed) == 1
    assert routed[0] is not prepared.sentinel
    assert isinstance(routed[0], AutoDevResult)
    assert routed[0].ticket_id == _TICKET_2566
    assert session.last_result == emitted_before
    assert session.status == SessionStatus.COMPLETED


def test_signal_stop_prepared_sentinel_discarded_when_session_settles_before_lock(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2566: a session that settles between the lockless snapshot and the lock
    is re-validated in-lock; the prepared value is dropped (idempotent no-op)."""
    session = _seed_headless_scope_case(tmp_path, monkeypatch)
    assert session.worktree_path is not None
    real_prepare = sentinel._prepare_headless_sentinel
    prepare_calls: list[object] = []

    def _prepare_then_settle(
        snapshot: Session, cwd: str, claude_session_id: object, ticket_id: object
    ) -> object:
        prepare_calls.append((snapshot, cwd, claude_session_id, ticket_id))
        prepared = real_prepare(snapshot, cwd, claude_session_id, ticket_id)
        state = load_state()
        next(
            s for s in state.sessions if s.id == session.id
        ).status = SessionStatus.COMPLETED
        save_state(state)
        return prepared

    monkeypatch.setattr(locked, "_prepare_headless_sentinel", _prepare_then_settle)
    monkeypatch.setattr(headless, "_apply_sentinel_to_task", _never_called)

    result = _invoke_hook_command(
        "signal-stop", _stop_payload(session.worktree_path, session_id=_CSID_2566)
    )

    assert result.exit_code == 0, result.output
    assert len(prepare_calls) == 1
    updated = _reload(session.id)
    assert updated.status == SessionStatus.COMPLETED
    assert updated.last_result is None
    assert updated.last_result_source is None
    events = read_events(
        consumer="test-2566-settled",
        event_types=[OrchestratorEventType.SESSION_COMPLETED],
    )
    assert not any(e.payload.get("session_id") == session.id for e in events)


# ---------------------------------------------------------------------------
# #4145: an IMPL completion over a conflicting branch parks at the Stop hook
# ---------------------------------------------------------------------------

_BRANCH_GATE = "branch_behind_main"


def _seed_impl_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[..., Path],
    *,
    conflict: bool = True,
    emitted: bool = True,
    transcript: bool = True,
    stage: Stage = Stage.IMPL,
) -> Path:
    """A headless DAEMON session on a real repo, its RUNNING row and its result.

    The session's worktree is the repo itself (``tmp_path / "worktree"``), so
    the row stamps it and the gate probes it. *emitted* records a ``cw result
    emit`` stage_complete; otherwise *transcript* writes only the transcript
    sentinel; with neither the Stop defers.
    """
    if conflict:
        conflicting_default_repo(make_git_repo, "worktree")
    else:
        seed_default_repo(make_git_repo, "worktree")
    session = _seed_session(tmp_path)
    worktree = session.worktree_path
    assert worktree is not None
    _write_hook_context_file(
        worktree, workspace_path=session.workspace_path, headless=True
    )
    write_clients_yaml(staged_client("client-a", session.workspace_path))
    if emitted:
        state = load_state()
        target = next(s for s in state.sessions if s.id == session.id)
        target.last_result = _sentinel_payload_2566()
        target.last_result_source = LastResultSource.EMIT_CLI
        save_state(state)
    elif transcript:
        home = tmp_path / "home-4145"
        frame = (
            "<<<AUTO_DEV_RESULT\n"
            + json.dumps(_sentinel_payload_2566())
            + "\nAUTO_DEV_RESULT>>>"
        )
        _write_stop_hook_transcript(home, worktree, _CSID_2566, frame)
        monkeypatch.setattr("cw._util.Path.home", lambda: home)
    save_dev_queue(
        DevQueueStore(
            tasks=[
                _make_ticket_task(
                    ticket_id=_TICKET_2566,
                    client="client-a",
                    session_id=session.id,
                    status=QueueItemStatus.RUNNING,
                    stage=stage,
                    worktree_path=worktree,
                )
            ]
        )
    )
    return worktree


def _stop_4145(worktree: Path) -> None:
    result = _invoke_hook_command(
        "signal-stop", _stop_payload(worktree, session_id=_CSID_2566)
    )
    assert result.exit_code == 0, result.output


def _only_row() -> TicketTask:
    (row,) = load_dev_queue().tasks
    return row


def _record_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[HeldLock, ...]]:
    """Wrap the one-row probe, recording the locks held at each call."""
    from cw.dispatch import branch_freshness

    held: list[tuple[HeldLock, ...]] = []
    real = branch_freshness.row_branch_conflicts

    def _recording(*args: Any, **kwargs: Any) -> frozenset[tuple[str, str]]:
        held.append(held_locks())
        return real(*args, **kwargs)

    monkeypatch.setattr(branch_freshness, "row_branch_conflicts", _recording)
    return held


@pytest.mark.parametrize("emitted", [True, False], ids=["emitted", "transcript"])
def test_a_conflicting_impl_stop_parks_at_impl(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[..., Path],
    emitted: bool,
) -> None:
    worktree = _seed_impl_stop(tmp_path, monkeypatch, make_git_repo, emitted=emitted)
    held = _record_probes(monkeypatch)

    _stop_4145(worktree)

    row = _only_row()
    assert (row.status, row.stage, row.disposition) == (
        QueueItemStatus.BLOCKED_ON_USER,
        Stage.IMPL,
        _BRANCH_GATE,
    )
    assert held == [()]


def test_a_clean_impl_stop_advances(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[..., Path],
) -> None:
    worktree = _seed_impl_stop(tmp_path, monkeypatch, make_git_repo, conflict=False)

    _stop_4145(worktree)

    row = _only_row()
    assert row.stage == Stage.REVIEW
    assert row.disposition != _BRANCH_GATE


@pytest.mark.parametrize(
    ("stage", "emitted"),
    [
        pytest.param(Stage.IMPL, False, id="deferred"),
        pytest.param(Stage.REVIEW, True, id="review-row"),
    ],
)
def test_a_deferred_stop_or_a_review_row_is_not_probed(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[..., Path],
    stage: Stage,
    emitted: bool,
) -> None:
    worktree = _seed_impl_stop(
        tmp_path,
        monkeypatch,
        make_git_repo,
        emitted=emitted,
        transcript=emitted,
        stage=stage,
    )
    held = _record_probes(monkeypatch)
    if not emitted:
        monkeypatch.setattr("cw._util.Path.home", lambda: tmp_path / "no-home")

    _stop_4145(worktree)

    assert held == []
    assert _only_row().disposition != _BRANCH_GATE


_PRE_LOCK_PROBE_FAILED = (
    "session=sess940g pre-lock branch-conflict probe failed; the IMPL "
    "branch_behind_main gate will not park on this Stop"
)


def test_a_queue_read_failure_fails_open_and_warns(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[..., Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The pre-lock read fails inside the queue loader; the routing read that
    follows succeeds, so the conflicting branch advances."""
    from cw.reconcile._shared import _routing

    worktree = _seed_impl_stop(tmp_path, monkeypatch, make_git_repo)
    reads: list[None] = []

    def _unreadable_once() -> DevQueueStore:
        reads.append(None)
        if len(reads) == 1:
            msg = "queue unreadable"
            raise OSError(msg)
        return load_dev_queue()

    monkeypatch.setattr(_routing, "load_dev_queue", _unreadable_once)

    with caplog.at_level(logging.WARNING):
        _stop_4145(worktree)

    assert len(reads) > 1
    assert _only_row().stage == Stage.REVIEW
    assert (
        f"find_running_task_for_session skipped for ticket {_only_row().ticket_id}: "
        "dev queue unreadable (OSError)"
    ) in [r.getMessage() for r in caplog.records]


def test_a_client_config_failure_fails_open_and_warns(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[..., Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    worktree = _seed_impl_stop(tmp_path, monkeypatch, make_git_repo)
    real = _deps.load_effective_clients
    loads: list[None] = []

    def _unloadable_once() -> dict[str, ClientConfig]:
        loads.append(None)
        if len(loads) == 1:
            msg = "clients.yaml unreadable"
            raise CwError(msg)
        return real()

    monkeypatch.setattr(_deps, "load_effective_clients", _unloadable_once)

    with caplog.at_level(logging.WARNING):
        _stop_4145(worktree)

    assert _only_row().stage == Stage.REVIEW
    assert _PRE_LOCK_PROBE_FAILED in [r.getMessage() for r in caplog.records]


def _strand_partial_routed_session(worktree: Path) -> None:
    """Stamp the staged-emit flag; name the session and give it a surface.

    Reconcile reads the ticket from an ``auto-dev/<ticket>`` session name.
    """
    context_path = worktree / HOOK_CONTEXT_RELATIVE_PATH
    context = json.loads(context_path.read_text(encoding="utf-8"))
    context[STAGED_EMIT_RESULT_KEY] = True
    context_path.write_text(json.dumps(context), encoding="utf-8")
    state = load_state()
    (session,) = state.sessions
    session.name = f"client-a/auto-dev/{_TICKET_2566}"
    session.surface_ref = _CSID_2566[:8]
    save_state(state)


def test_a_reconcile_replay_leaves_the_impl_conflict_park(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[..., Path],
) -> None:
    """A partial-route park holds when the session leaves the daemon roster."""
    worktree = _seed_impl_stop(tmp_path, monkeypatch, make_git_repo)
    _strand_partial_routed_session(worktree)

    result = _invoke_hook_command(
        "signal-stop",
        _stop_payload(
            worktree, session_id=_CSID_2566, background_tasks=[{"id": "task-1"}]
        ),
    )
    assert result.exit_code == 0, result.output
    parked = _only_row()
    assert (parked.status, parked.disposition) == (
        QueueItemStatus.BLOCKED_ON_USER,
        _BRANCH_GATE,
    )
    (session,) = load_state().sessions
    assert session.status == SessionStatus.ACTIVE

    # A non-empty roster without this session's surface keeps the outage guard
    # quiet and makes the session a phantom.
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "live-ref"}],
    )
    state = load_state()
    state.sessions.append(
        _make_daemon_session(
            id="alive",
            name="client-a/alive",
            client="client-a",
            workspace_path=session.workspace_path,
            worktree_path=tmp_path / "alive-worktree",
            surface_ref="live-ref",
            started_at=datetime.now(UTC),
        )
    )
    save_state(state)
    with freeze_time(datetime.now(UTC) + timedelta(seconds=SPAWN_GRACE_SECONDS + 60)):
        reconcile()

    row = _only_row()
    assert (row.status, row.stage, row.disposition, row.session_id) == (
        QueueItemStatus.BLOCKED_ON_USER,
        Stage.IMPL,
        _BRANCH_GATE,
        session.id,
    )
    reloaded = _reload(session.id)
    assert reloaded.status == SessionStatus.COMPLETED
    assert reloaded.completed_reason == CompletionReason.NORMAL
    pages = read_events(
        consumer="test-4145-replay",
        event_types=[OrchestratorEventType.SENTINEL_STAGE_MISMATCH],
    )
    assert pages == []


# ---------------------------------------------------------------------------
# #4598: the comment ids a result reports are looked up after the locks release
# ---------------------------------------------------------------------------

_POSTED_URL = "https://github.com/OWNER/REPO/issues/2566#issuecomment-900"
_POSTED_NODE = "IC_kwDORXDxKc8AAAAB5JTa6A"


def _seed_reporting_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[..., Path],
) -> tuple[Path, FakeGhCli]:
    """A clean IMPL Stop whose emitted result reports one comment by URL."""
    gh = FakeGhCli().install(monkeypatch)
    worktree = _seed_impl_stop(tmp_path, monkeypatch, make_git_repo, conflict=False)
    state = load_state()
    (session,) = state.sessions
    session.last_result = {
        **_sentinel_payload_2566(),
        "posted_comment_ids": [_POSTED_URL],
    }
    save_state(state)
    return worktree, gh


def _comments_reply() -> str:
    envelope = json.loads(
        issue_envelope_json(((_POSTED_NODE, "done", "2026-11-01T00:00:00Z"),))
    )
    envelope["comments"][0]["url"] = _POSTED_URL
    return json.dumps({"comments": envelope["comments"]})


def test_stop_converts_claim_after_locks_release(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[..., Path],
) -> None:
    worktree, gh = _seed_reporting_stop(tmp_path, monkeypatch, make_git_repo)
    gh.reply(
        "issue", "view", _TICKET_2566, "--json", "comments", stdout=_comments_reply()
    )

    _stop_4145(worktree)

    row = _only_row()
    assert row.stage == Stage.REVIEW
    assert [c.comment_id for c in row.posted_comments] == [_POSTED_NODE]
    lookups = [
        locks
        for record, locks in zip(gh.records, gh.lock_snapshots, strict=True)
        if "comments" in record.argv
    ]
    assert lookups == [()]


def test_stop_survives_lookup_failure(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[..., Path],
) -> None:
    worktree, _ = _seed_reporting_stop(tmp_path, monkeypatch, make_git_repo)

    _stop_4145(worktree)

    row = _only_row()
    assert row.stage == Stage.REVIEW
    (claim,) = row.posted_comments
    assert (claim.comment_id, claim.looked_up) == (_POSTED_URL, False)


def test_stop_survives_an_unexpected_lookup_error(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[..., Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    from cw.dispatch import claimed_comments

    def _boom(*_args: object) -> None:
        msg = "disk detail"
        raise OSError(msg)

    monkeypatch.setattr(claimed_comments, "resolve_ticket_claims", _boom)
    worktree, _ = _seed_reporting_stop(tmp_path, monkeypatch, make_git_repo)

    with caplog.at_level(logging.WARNING):
        _stop_4145(worktree)

    assert "claimed comment lookup skipped at session stop" in caplog.text
    assert "disk detail" not in caplog.text


def test_stop_without_a_reported_id_looks_nothing_up(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[..., Path],
) -> None:
    from cw.dispatch import claimed_comments

    lookup = Mock()
    monkeypatch.setattr(claimed_comments, "resolve_ticket_claims", lookup)
    worktree = _seed_impl_stop(tmp_path, monkeypatch, make_git_repo, conflict=False)
    _stop_4145(worktree)
    lookup.assert_not_called()


def test_a_stop_without_a_ticket_reads_no_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cw.cli.stop_hook import command

    read = Mock()
    monkeypatch.setattr(command, "load_dev_queue", read)
    command._look_up_claimed_comments(_make_daemon_session(), {})
    read.assert_not_called()
