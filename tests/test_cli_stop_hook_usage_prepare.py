"""Stop-hook recording of claude-native usage (#4101, RFC 0022 M1).

``cw signal-stop`` reads the session transcript before ``sessions_lock``
(``locked._prepare_usage_before_lock`` -> ``usage_prepare._prepare_claude_usage``)
and assigns ``session.usage`` in the same ``save_state`` that marks the session
COMPLETED. On the hook-routed headless path the prepared tokens are also added
to ``TicketTask.total_tokens`` once, under the queue lock (R15, option B).

The redacted-capture transcripts under ``tests/fixtures/claude_usage`` are
copied byte for byte. The new modules are patched by dotted string so this file
imports nothing from them.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from cw._lock_guard import held_locks
from cw._util import claude_project_dir
from cw.config import load_effective_clients, load_state, save_state
from cw.dev_queue import dev_queue_lock, load_dev_queue
from cw.dispatch import _apply_events_to_store
from cw.dispatch.routing.cost import _accumulate_task_cost
from cw.events import read_events
from cw.models import (
    HOOK_CONTEXT_RELATIVE_PATH,
    STAGED_EMIT_RESULT_KEY,
    LastResultSource,
    OrchestratorEventType,
    QueueItemStatus,
    Session,
    SessionOrigin,
    SessionStatus,
    Stage,
)
from cw.models.usage import SessionUsage, UsageState, UsageUnavailableReason
from tests._clients_yaml import staged_client, write_clients_yaml
from tests._queue_peek_helpers import make_transcript
from tests._reconcile_helpers import _stage_complete_payload
from tests._shared.session_seeding import _make_ticket_task, _usage
from tests._shared.stop_hook_context import (
    _invoke_hook_command,
    _read_context,
    _seed_running_row,
    _seed_session,
    _stop_payload,
    _write_hook_context_file,
)

_PINNED_LOGGER = "cw.cli.stop_hook"
_CSID = "claude-uuid-4101"
_TICKET = "940"
_SESSION_ID = "sess940g"
_FIXTURE_TOTAL = 3691
_FIXTURE_START_CONTEXT = 1102
_MARKER = "MARKER-4101-transcript-text"
_USAGE_WARNING = "usage_unavailable: "
_FIXTURES = Path(__file__).parent / "fixtures" / "claude_usage"
_READER = "cw.cli.stop_hook.usage_prepare.read_transcript_usage"


def _install_transcript(
    worktree: Path, *, subagent: bool = True, csid: str = _CSID
) -> Path:
    """Byte-copy the fixtures into *worktree*'s Claude project dir."""
    project_dir = claude_project_dir(worktree)
    project_dir.mkdir(parents=True, exist_ok=True)
    fixtures = _FIXTURES
    main = project_dir / f"{csid}.jsonl"
    main.write_bytes((fixtures / "main.jsonl").read_bytes())
    if subagent:
        sub_dir = project_dir / csid / "subagents"
        sub_dir.mkdir(parents=True)
        (sub_dir / "agent-a1.jsonl").write_bytes(
            (fixtures / "subagent.jsonl").read_bytes()
        )
    return main


def _seed(
    tmp_path: Path,
    *,
    headless: bool = False,
    transcript: bool = True,
    prior: SessionUsage | None = None,
) -> tuple[Session, Path]:
    """A DAEMON session plus its worktree, with a transcript by default."""
    session = _seed_session(tmp_path)
    assert session.worktree_path is not None
    worktree = session.worktree_path
    _write_hook_context_file(
        worktree, workspace_path=session.workspace_path, headless=headless
    )
    if prior is not None:
        state = load_state()
        next(s for s in state.sessions if s.id == session.id).usage = prior
        save_state(state)
    if transcript:
        _install_transcript(worktree)
    return session, worktree


def _stop(worktree: Path, **extra: object) -> None:
    result = _invoke_hook_command(
        "signal-stop", _stop_payload(worktree, session_id=_CSID, **extra)
    )
    assert result.exit_code == 0, result.output


def _reload(session_id: str = _SESSION_ID) -> Session:
    return next(s for s in load_state().sessions if s.id == session_id)


def _usage_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == _PINNED_LOGGER and r.getMessage().startswith(_USAGE_WARNING)
    ]


def _never_called(*_args: object, **_kwargs: object) -> Any:
    msg = "the transcript reader must not run on this path"
    raise AssertionError(msg)


def _stage_emitted_result(session: Session, worktree: Path) -> None:
    """Persist a routable ``cw result emit`` stage_complete on the session."""
    payload = _stage_complete_payload()
    payload["ticket_id"] = _TICKET
    state = load_state()
    target = next(s for s in state.sessions if s.id == session.id)
    target.last_result = payload
    target.last_result_source = LastResultSource.EMIT_CLI
    save_state(state)
    assert worktree.is_dir()


def _seed_routed(tmp_path: Path) -> tuple[Session, Path]:
    """Headless session, staged client, RUNNING IMPL row, emitted stage_complete."""
    session, worktree = _seed(tmp_path, headless=True)
    write_clients_yaml(
        staged_client("client-a", session.workspace_path, sentinel_mismatch_veto=True)
    )
    _stage_emitted_result(session, worktree)
    _seed_running_row(worktree, stage=Stage.IMPL)
    return session, worktree


def _row() -> Any:
    tasks = load_dev_queue().tasks
    assert len(tasks) == 1
    return tasks[0]


def _consume_completed_events() -> None:
    events = read_events(
        consumer="test-4101", event_types=[OrchestratorEventType.SESSION_COMPLETED]
    )
    assert events
    clients = load_effective_clients()
    with dev_queue_lock():
        _apply_events_to_store(load_dev_queue(), events, clients)


# ---------------------------------------------------------------------------
# AC5 first (RED before any source change): routed headless path, exactly once
# ---------------------------------------------------------------------------


def test_hook_routed_headless_path_accumulates_tokens_exactly_once(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    session, worktree = _seed_routed(tmp_path)

    _stop(worktree)
    after_hook = _row()
    assert after_hook.total_tokens == _FIXTURE_TOTAL
    _consume_completed_events()

    row = _row()
    assert row.total_tokens == _FIXTURE_TOTAL
    assert row.total_tokens != 2 * _FIXTURE_TOTAL
    assert row.status is QueueItemStatus.PENDING
    assert row.stage is Stage.REVIEW
    assert row.session_id is None
    assert _reload(session.id).status is SessionStatus.COMPLETED


def test_accumulate_task_cost_adds_a_stop_completed_claude_session(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    _session, worktree = _seed(tmp_path)
    _stop(worktree)
    task = _make_ticket_task(ticket_id=_TICKET, client="client-a")

    _accumulate_task_cost(task, _SESSION_ID)

    assert task.total_tokens == _FIXTURE_TOTAL


def test_non_routed_completion_is_accumulated_only_by_the_consumer(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    session, worktree = _seed(tmp_path)
    write_clients_yaml(staged_client("client-a", session.workspace_path))
    _seed_running_row(worktree, stage=Stage.IMPL)

    _stop(worktree)

    assert _row().total_tokens is None
    _consume_completed_events()
    assert _row().total_tokens == _FIXTURE_TOTAL


def test_partial_route_with_background_tasks_counts_no_tokens(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    """Known limit: a ``complete_session=False`` route carries no prepared usage."""
    session, worktree = _seed_routed(tmp_path)
    context_path = worktree / HOOK_CONTEXT_RELATIVE_PATH
    context = _read_context(worktree)
    context[STAGED_EMIT_RESULT_KEY] = True
    context_path.write_text(json.dumps(context), encoding="utf-8")

    _stop(worktree, background_tasks=[{"id": "t-1", "description": "bg"}])

    assert _row().status is QueueItemStatus.PENDING
    assert _row().total_tokens is None
    assert _reload(session.id).usage is None
    assert _reload(session.id).status is SessionStatus.ACTIVE

    _stop(worktree)

    assert _reload(session.id).status is SessionStatus.COMPLETED
    assert _reload(session.id).usage is not None
    assert _row().total_tokens is None


# ---------------------------------------------------------------------------
# AC1 / AC2 / AC4: recorded on the Stop path
# ---------------------------------------------------------------------------


def test_stop_records_usage_start_context_and_subagents(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    session, worktree = _seed(tmp_path, headless=False)

    _stop(worktree)

    updated = _reload(session.id)
    assert updated.status is SessionStatus.COMPLETED
    usage = updated.usage
    assert usage is not None
    assert usage.state is UsageState.PARTIAL
    assert usage.total_tokens == _FIXTURE_TOTAL
    assert usage.start_context_tokens == _FIXTURE_START_CONTEXT
    assert usage.subagent_transcripts == 1
    assert usage.subagents["m1"].output_tokens == 7
    assert usage.unavailable_turns == 1
    assert updated.cost_usd is None
    assert updated.cost_breakdown is None


def test_headless_routed_completion_also_records_session_usage(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    session, worktree = _seed_routed(tmp_path)

    _stop(worktree)

    usage = _reload(session.id).usage
    assert usage is not None
    assert usage.total_tokens == _FIXTURE_TOTAL


# ---------------------------------------------------------------------------
# R1: ordering and no lock held during the read
# ---------------------------------------------------------------------------


def test_usage_is_set_before_session_completed_is_recorded(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cw.cli.stop_hook import command

    _session, worktree = _seed(tmp_path)
    real_record = command.record_event
    seen: list[SessionUsage | None] = []

    def _spy(event_type: OrchestratorEventType, *args: Any, **kwargs: Any) -> Any:
        if event_type is OrchestratorEventType.SESSION_COMPLETED:
            seen.append(_reload().usage)
        return real_record(event_type, *args, **kwargs)

    monkeypatch.setattr(command, "record_event", _spy)

    _stop(worktree)

    assert len(seen) == 1
    assert seen[0] is not None
    assert seen[0].total_tokens == _FIXTURE_TOTAL


def test_the_transcript_is_read_once_with_no_lock_held(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cw.cli.stop_hook import usage_prepare

    _session, worktree = _seed(tmp_path)
    real_reader = usage_prepare.read_transcript_usage
    real_locator = usage_prepare.locate_transcript
    reads: list[tuple[object, ...]] = []
    locates: list[tuple[object, ...]] = []

    def _reader(*args: Any, **kwargs: Any) -> SessionUsage:
        reads.append(held_locks())
        return real_reader(*args, **kwargs)

    def _locator(*args: Any, **kwargs: Any) -> Any:
        locates.append(held_locks())
        return real_locator(*args, **kwargs)

    monkeypatch.setattr(usage_prepare, "read_transcript_usage", _reader)
    monkeypatch.setattr(usage_prepare, "locate_transcript", _locator)

    _stop(worktree)

    assert reads == [()]
    assert locates
    assert all(held == () for held in locates)


# ---------------------------------------------------------------------------
# Skips: the reader is not called and usage stays None
# ---------------------------------------------------------------------------


def _skip_bg_with_staged(tmp_path: Path) -> tuple[Path, dict[str, object]]:
    _session, worktree = _seed_routed(tmp_path)
    return worktree, {"background_tasks": [{"id": "t-1", "description": "bg"}]}


def _skip_user_origin(tmp_path: Path) -> tuple[Path, dict[str, object]]:
    session, worktree = _seed(tmp_path)
    state = load_state()
    next(s for s in state.sessions if s.id == session.id).origin = SessionOrigin.USER
    save_state(state)
    return worktree, {}


def _skip_status(status: SessionStatus) -> Any:
    def _build(tmp_path: Path) -> tuple[Path, dict[str, object]]:
        session, worktree = _seed(tmp_path)
        state = load_state()
        next(s for s in state.sessions if s.id == session.id).status = status
        save_state(state)
        return worktree, {}

    return _build


def _skip_missing_session(tmp_path: Path) -> tuple[Path, dict[str, object]]:
    session, worktree = _seed(tmp_path)
    state = load_state()
    state.sessions = [s for s in state.sessions if s.id != session.id]
    save_state(state)
    return worktree, {}


def _skip_headless_defers(tmp_path: Path) -> tuple[Path, dict[str, object]]:
    _session, worktree = _seed(tmp_path, headless=True)
    return worktree, {}


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(_skip_bg_with_staged, id="background-tasks-pending"),
        pytest.param(_skip_user_origin, id="user-origin"),
        pytest.param(_skip_status(SessionStatus.COMPLETED), id="already-completed"),
        pytest.param(_skip_status(SessionStatus.IDLE), id="already-idle"),
        pytest.param(_skip_status(SessionStatus.TIMED_OUT), id="already-timed-out"),
        pytest.param(_skip_missing_session, id="missing-session"),
        pytest.param(_skip_headless_defers, id="headless-no-sentinel-defers"),
    ],
)
def test_prepare_skips_when_the_stop_will_not_complete(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    build: Any,
) -> None:
    worktree, extra = build(tmp_path)
    monkeypatch.setattr(_READER, _never_called)
    before = [s.usage for s in load_state().sessions]

    _stop(worktree, **extra)

    assert [s.usage for s in load_state().sessions] == before
    assert all(usage is None for usage in before)


# ---------------------------------------------------------------------------
# R5 / R12: missing transcript, one warning, no transcript text
# ---------------------------------------------------------------------------


def test_missing_transcript_records_unavailable_and_warns_once(
    tmp_config_dir: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    session, worktree = _seed(tmp_path, transcript=False)

    with caplog.at_level(logging.WARNING, logger=_PINNED_LOGGER):
        _stop(worktree)

    updated = _reload(session.id)
    assert updated.status is SessionStatus.COMPLETED
    assert updated.usage is not None
    assert updated.usage.state is UsageState.UNAVAILABLE
    assert updated.usage.unavailable_reason is UsageUnavailableReason.TRANSCRIPT_MISSING
    assert updated.usage.unavailable_turns == 0
    warnings = _usage_warnings(caplog)
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        f"usage_unavailable: role=claude-native session={session.id} "
        f"ticket={_TICKET} stage=session reason=transcript_missing"
    )


def test_no_log_record_carries_transcript_text_or_a_decode_error(
    tmp_config_dir: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _session, worktree = _seed(tmp_path)
    main = claude_project_dir(worktree) / f"{_CSID}.jsonl"
    with main.open("ab") as handle:
        handle.write(f'\n{{"type": "assistant", "note": "{_MARKER}"'.encode())

    with caplog.at_level(logging.DEBUG):
        _stop(worktree)

    assert _reload().usage is not None
    assert _MARKER not in caplog.text
    assert "JSONDecodeError" not in caplog.text
    assert "Expecting" not in caplog.text


def test_transcript_under_the_worktree_is_found_when_the_hook_cwd_differs(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    session, worktree = _seed(tmp_path, transcript=False)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _write_hook_context_file(elsewhere, workspace_path=session.workspace_path)
    _install_transcript(worktree)

    _stop(elsewhere)

    usage = _reload(session.id).usage
    assert usage is not None
    assert usage.total_tokens == _FIXTURE_TOTAL


def test_a_non_string_claude_session_id_is_a_missing_transcript(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    session, worktree = _seed(tmp_path)

    result = _invoke_hook_command(
        "signal-stop", _stop_payload(worktree, session_id=None)
    )

    assert result.exit_code == 0, result.output
    usage = _reload(session.id).usage
    assert usage is not None
    assert usage.unavailable_reason is UsageUnavailableReason.TRANSCRIPT_MISSING


def test_cwd_candidate_wins_over_the_worktree_candidate(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, worktree = _seed(tmp_path, transcript=False)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _write_hook_context_file(elsewhere, workspace_path=session.workspace_path)
    _install_transcript(worktree, subagent=False)
    only_in_cwd = claude_project_dir(elsewhere)
    only_in_cwd.mkdir(parents=True)
    make_transcript(
        only_in_cwd / f"{_CSID}.jsonl",
        [
            {
                "type": "assistant",
                "message": {
                    "id": "msg_cwd",
                    "model": "m9",
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            }
        ],
    )

    _stop(elsewhere)

    usage = _reload(session.id).usage
    assert usage is not None
    assert list(usage.by_model) == ["m9"]


# ---------------------------------------------------------------------------
# R18 / R16: fail open
# ---------------------------------------------------------------------------


def test_snapshot_failure_fails_open_and_warns_once(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from cw.cli.stop_hook import locked

    session, worktree = _seed(tmp_path)
    real_load = locked.load_state

    def _fail_pre_lock() -> Any:
        if held_locks() == ():
            msg = "pre-lock sessions.json read failed"
            raise OSError(msg)
        return real_load()

    monkeypatch.setattr(locked, "load_state", _fail_pre_lock)

    with caplog.at_level(logging.WARNING, logger=_PINNED_LOGGER):
        _stop(worktree)

    updated = _reload(session.id)
    assert updated.status is SessionStatus.COMPLETED
    assert updated.usage is None
    expected = (
        f"session={session.id} pre-lock usage snapshot failed; "
        "claude usage not recorded for this Stop"
    )
    records = [r for r in caplog.records if expected in r.getMessage()]
    assert len(records) == 1
    assert records[0].exc_info is not None


def test_snapshot_failure_keeps_the_prior_usage_record(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cw.cli.stop_hook import locked

    prior = _usage(1, 1)
    session, worktree = _seed(tmp_path, prior=prior)
    real_load = locked.load_state

    def _fail_pre_lock() -> Any:
        if held_locks() == ():
            msg = "pre-lock sessions.json read failed"
            raise OSError(msg)
        return real_load()

    monkeypatch.setattr(locked, "load_state", _fail_pre_lock)

    _stop(worktree)

    assert _reload(session.id).status is SessionStatus.COMPLETED
    assert _reload(session.id).usage == prior


def test_a_context_without_a_ticket_id_warns_with_ticket_none(
    tmp_config_dir: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _session, worktree = _seed(tmp_path, transcript=False)
    context = _read_context(worktree)
    del context["ticket_id"]
    (worktree / HOOK_CONTEXT_RELATIVE_PATH).write_text(
        json.dumps(context), encoding="utf-8"
    )

    with caplog.at_level(logging.WARNING, logger=_PINNED_LOGGER):
        _stop(worktree)

    warnings = _usage_warnings(caplog)
    assert len(warnings) == 1
    assert " ticket=none " in warnings[0].getMessage()


def test_read_failure_fails_open_without_leaking_the_exception_text(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session, worktree = _seed(tmp_path)

    def _boom(*_args: object, **_kwargs: object) -> Any:
        raise RuntimeError(_MARKER)

    monkeypatch.setattr(_READER, _boom)

    with caplog.at_level(logging.DEBUG):
        _stop(worktree)

    updated = _reload(session.id)
    assert updated.status is SessionStatus.COMPLETED
    assert updated.usage is None
    records = [
        r for r in caplog.records if "pre-lock usage read failed" in r.getMessage()
    ]
    assert len(records) == 1
    assert "RuntimeError" in records[0].getMessage()
    assert records[0].exc_info is None
    assert _MARKER not in caplog.text


# ---------------------------------------------------------------------------
# R11: resume
# ---------------------------------------------------------------------------


def _recorded_transcript(worktree: Path) -> None:
    project_dir = claude_project_dir(worktree)
    project_dir.mkdir(parents=True, exist_ok=True)
    make_transcript(
        project_dir / f"{_CSID}.jsonl",
        [
            {
                "type": "assistant",
                "message": {
                    "id": "msg_r1",
                    "model": "m1",
                    "usage": {
                        "input_tokens": 40,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                        "output_tokens": 60,
                    },
                },
            }
        ],
    )


def test_resume_overwrites_a_smaller_recorded_usage_with_a_larger_one(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    session, worktree = _seed(tmp_path, transcript=False, prior=_usage(1, 1))
    _recorded_transcript(worktree)

    _stop(worktree)

    usage = _reload(session.id).usage
    assert usage is not None
    assert usage.state is UsageState.RECORDED
    assert usage.total_tokens == 100


def test_resume_partial_overwrites_a_recorded_usage(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    session, worktree = _seed(tmp_path, prior=_usage(1, 1))

    _stop(worktree)

    usage = _reload(session.id).usage
    assert usage is not None
    assert usage.state is UsageState.PARTIAL
    assert usage.total_tokens == _FIXTURE_TOTAL


def test_resume_never_downgrades_to_unavailable_but_still_warns(
    tmp_config_dir: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    prior = _usage(1, 1)
    session, worktree = _seed(tmp_path, transcript=False, prior=prior)

    with caplog.at_level(logging.WARNING, logger=_PINNED_LOGGER):
        _stop(worktree)

    assert _reload(session.id).usage == prior
    assert _reload(session.id).status is SessionStatus.COMPLETED
    warnings = _usage_warnings(caplog)
    assert len(warnings) == 1
    assert warnings[0].getMessage().endswith("reason=transcript_missing")


def test_resume_overwrites_an_unavailable_record_with_a_new_unavailable_one(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    prior = SessionUsage(
        state=UsageState.UNAVAILABLE,
        unavailable_reason=UsageUnavailableReason.NO_OUTPUT,
    )
    session, worktree = _seed(tmp_path, transcript=False, prior=prior)

    _stop(worktree)

    usage = _reload(session.id).usage
    assert usage is not None
    assert usage.unavailable_reason is UsageUnavailableReason.TRANSCRIPT_MISSING
