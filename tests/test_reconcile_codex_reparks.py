"""Tests for cw.reconcile.codex_reparks — reconcile-tick re-evaluation of
live-writer codex-orphan parks (GitHub #2307).

The boot pass (``cw.reconcile.codex_boot``) parks an orphan whose worktree may
still hold a codex writer and deliberately leaves its ``Session`` ACTIVE. The
row's own ``session_id`` is cleared on park, so ``codex_orphan_session_id`` is
the only link back to that session. These tests drive the sweep that follows
that link on every reconcile tick and, once the writer is affirmatively gone,
applies the boot pass's own clean-path logic.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import psutil
import pytest
from freezegun import freeze_time

from cw.config import (
    load_clients,
    load_state,
    orchestrator_config_file,
    save_state,
    sessions_lock,
)
from cw.dev_queue import load_dev_queue, save_dev_queue
from cw.events import read_events
from cw.models import (
    TERMINAL_SESSION_STATUSES,
    CompletionReason,
    CwState,
    DevQueueStore,
    OrchestratorConfig,
    OrchestratorEventType,
    QueueItemStatus,
    ReapPolicy,
    SessionStatus,
    Stage,
    TicketTask,
)
from cw.reconcile import codex_boot, codex_reparks, reconcile
from cw.reconcile.codex_boot import (
    _PARK_REASON_DIRTY_WORKTREE,
    _PARK_REASON_PROCESS_SCAN_INCONCLUSIVE,
    _PARK_REASON_REAP_POLICY_NOT_AUTO,
    CLEAN_PROBE_MAX_AGE_SECONDS,
    CODEX_ORPHAN_CLEAN_REQUEUE_REASON,
    CODEX_ORPHANED_AT_BOOT_DISPOSITION,
    CleanProbes,
    _OrphanDisposition,
    reap_orphaned_codex_sessions_at_boot,
)
from cw.reconcile.codex_reparks import (
    _LIVE_WRITER_RESCAN_BACKOFF_SECONDS,
    CODEX_ORPHAN_CLEAN_REQUEUE_REASON_AT_RECONCILE,
    CODEX_ORPHAN_CLOSE_REASON_AT_RECONCILE,
    _act_on_live_writer_repark_candidates,
    _ReparkCandidate,
    capture_repark_probes,
    run_codex_live_writer_reparks,
)
from tests._clients_yaml import review_backend_clients, write_clients_yaml
from tests._codex_recovery_helpers import (
    _STARTED_AT,
    _completed_events,
    _FakeCodex,
    _forbid_os_kill,
    _live_writer,
    _no_codex_process,
    _record_git_lock_state,
    _requeued_events,
    _seed_clean_codex_orphan,
)
from tests._reconcile_helpers import _mk_headless_daemon_session
from tests._shared.git_repos import commit_tracked_file, git_in

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.models import ClientConfig, Session

_PARKED_AT = datetime(2026, 1, 1, 0, 30, 0, tzinfo=UTC)
_NOW = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
_TICKET = "T-orphan"
_CLIENT = "client-a"
_OTHER_CLIENT = "client-b"
# Every status a Session can still leave: the ones a recovery must not leave
# behind on the orphan it recovers (#2307 review round 1).
_NON_TERMINAL_SESSION_STATUSES = tuple(
    status for status in SessionStatus if status not in TERMINAL_SESSION_STATUSES
)


def _config(*, auto: bool) -> OrchestratorConfig:
    return OrchestratorConfig(
        reap_policy=ReapPolicy.AUTO if auto else ReapPolicy.SIGNAL_ONLY
    )


def _capture(
    *, auto: bool, now: datetime = _NOW, clients: dict[str, ClientConfig] | None = None
) -> CleanProbes:
    """The lockless pre-pass: capture every due candidate's clean probe."""
    probes = CleanProbes()
    capture_repark_probes(
        load_state(),
        load_dev_queue().tasks,
        now=now,
        clients=clients if clients is not None else load_clients(),
        config=_config(auto=auto),
        probes=probes,
    )
    return probes


def _sweep(
    probes: CleanProbes | None, *, auto: bool = True, now: datetime = _NOW
) -> list[str]:
    """The in-lock sweep alone, consuming *probes* under the held lock."""
    with sessions_lock():
        return run_codex_live_writer_reparks(
            now=now, config=_config(auto=auto), clients=load_clients(), probes=probes
        )


def _run(*, auto: bool, now: datetime = _NOW) -> list[str]:
    """Run the sweep the way reconcile does: capture the clean probes before
    the lock (#2563), then sweep under the held sessions_lock, scoped to every
    configured client."""
    return _sweep(_capture(auto=auto, now=now), auto=auto, now=now)


def _park_as_live_writer_orphan(
    *, rescan_at: datetime | None = None, linked: bool = True
) -> Session:
    """Put the seeded RUNNING row into the boot pass's live-writer park shape."""
    session = load_state().sessions[0]
    store = load_dev_queue()
    task = store.tasks[0]
    task.status = QueueItemStatus.BLOCKED_ON_USER
    task.disposition = CODEX_ORPHANED_AT_BOOT_DISPOSITION
    task.completed_at = _PARKED_AT
    task.session_id = None
    task.codex_orphan_session_id = session.id if linked else None
    task.codex_orphan_rescan_next_eligible_at = rescan_at
    save_dev_queue(store)
    return session


def _seed_parked(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    *,
    rescan_at: datetime | None = None,
    linked: bool = True,
) -> tuple[Path, Session]:
    repo, _ = _seed_clean_codex_orphan(tmp_config_dir, tmp_path, make_git_repo)
    return repo, _park_as_live_writer_orphan(rescan_at=rescan_at, linked=linked)


def _task() -> TicketTask:
    return load_dev_queue().tasks[0]


def _session() -> Session:
    return load_state().sessions[0]


def _spy_process_iter(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    calls: list[object] = []

    def _spy(attrs: object) -> list[object]:
        calls.append(attrs)
        return []

    monkeypatch.setattr(psutil, "process_iter", _spy)
    return calls


def _assert_still_parked(session: Session) -> TicketTask:
    """The park is intact and still linked to *session*."""
    task = _task()
    assert task.status is QueueItemStatus.BLOCKED_ON_USER
    assert task.disposition == CODEX_ORPHANED_AT_BOOT_DISPOSITION
    assert task.codex_orphan_session_id == session.id
    assert task.session_id is None
    return task


def _assert_session_active() -> None:
    session = _session()
    assert session.status is SessionStatus.ACTIVE
    assert session.completed_at is None
    assert session.completed_reason is None


def _assert_session_closed() -> None:
    session = _session()
    assert session.status is SessionStatus.COMPLETED
    assert session.completed_reason is CompletionReason.CRASHED
    assert session.completed_at is not None


def _assert_left_parked_and_unlinked() -> None:
    task = _task()
    assert task.status is QueueItemStatus.BLOCKED_ON_USER
    assert task.disposition == CODEX_ORPHANED_AT_BOOT_DISPOSITION
    assert task.codex_orphan_session_id is None
    assert task.codex_orphan_rescan_next_eligible_at is None


def _close_audit(
    session: Session, *, disposition: str, detail: str
) -> dict[str, object]:
    return {
        "session_id": session.id,
        "session_name": session.name,
        "client": _CLIENT,
        "ticket_id": _TICKET,
        "crashed": True,
        "salvaged": False,
        "reason": CODEX_ORPHAN_CLOSE_REASON_AT_RECONCILE,
        "disposition": disposition,
        "detail": detail,
    }


def _requeue_payload(session: Session) -> dict[str, object]:
    return {
        "ticket_id": _TICKET,
        "client": _CLIENT,
        "from_stage": Stage.REVIEW,
        "to_stage": Stage.REVIEW,
        "reason": CODEX_ORPHAN_CLEAN_REQUEUE_REASON_AT_RECONCILE,
        "session_id": session.id,
    }


def test_writer_exits_between_ticks_closes_session_and_requeues(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The writer is gone and the tree is clean under ``auto``: the session
    closes with its audit event and the row goes back to PENDING."""
    _, session = _seed_parked(
        tmp_config_dir,
        tmp_path,
        make_git_repo,
        rescan_at=_NOW - timedelta(seconds=1),
    )
    _no_codex_process(monkeypatch)

    assert _run(auto=True) == [_TICKET]

    _assert_session_closed()
    assert _completed_events("test-reparks-exit-completed") == [
        _close_audit(
            session,
            disposition="requeued",
            detail=CODEX_ORPHAN_CLEAN_REQUEUE_REASON,
        )
    ]
    task = _task()
    assert task.status is QueueItemStatus.PENDING
    assert task.stage is Stage.REVIEW
    assert task.session_id is None
    assert task.disposition is None
    assert task.codex_orphan_session_id is None
    assert task.codex_orphan_rescan_next_eligible_at is None
    assert _requeued_events("test-reparks-exit-requeued") == [_requeue_payload(session)]


@pytest.mark.parametrize("auto", [True, False])
@pytest.mark.parametrize("status", _NON_TERMINAL_SESSION_STATUSES)
def test_writer_gone_closes_the_orphan_whatever_its_non_terminal_status(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: SessionStatus,
    auto: bool,
) -> None:
    """#2307 review round 1: an orphan that went BACKGROUNDED after the park
    is not ACTIVE/IDLE, but it is not closed either, and it still holds a
    client-ceiling slot. Whatever its non-terminal status, the audited close
    lands before the row is requeued (or left parked), so no non-terminal
    codex session survives a recovery."""
    _, session = _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    state = load_state()
    state.sessions[0].status = status
    save_state(state)
    _no_codex_process(monkeypatch)

    assert _run(auto=auto) == ([_TICKET] if auto else [])

    assert _session().status in TERMINAL_SESSION_STATUSES
    _assert_session_closed()
    assert _completed_events(f"test-reparks-{status}-{auto}-completed") == [
        _close_audit(
            session,
            disposition="requeued" if auto else "parked",
            detail=(
                CODEX_ORPHAN_CLEAN_REQUEUE_REASON
                if auto
                else _PARK_REASON_REAP_POLICY_NOT_AUTO
            ),
        )
    ]
    if auto:
        assert _task().status is QueueItemStatus.PENDING
        assert _requeued_events(f"test-reparks-{status}-requeued") == [
            _requeue_payload(session)
        ]
    else:
        _assert_left_parked_and_unlinked()


def test_still_live_writer_leaves_everything_untouched(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A codex process still sits in the worktree: nothing closes, nothing is
    signalled, and only the rescan backoff moves. The return list is empty —
    a rescan that still finds a writer transitioned nothing to PENDING."""
    repo, session = _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    writer = _FakeCodex(repo, pid=4242)
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: [writer])
    sent = _forbid_os_kill(monkeypatch)

    assert _run(auto=True) == []

    assert writer.signals == []
    assert sent == []
    _assert_session_active()
    task = _assert_still_parked(session)
    assert task.codex_orphan_rescan_next_eligible_at == _NOW + timedelta(
        seconds=_LIVE_WRITER_RESCAN_BACKOFF_SECONDS
    )
    assert _completed_events("test-reparks-live-completed") == []
    assert _requeued_events("test-reparks-live-requeued") == []


def test_inconclusive_scan_stays_parked(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A codex candidate whose cwd psutil could not read is never "no writer"."""
    repo, session = _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    unreadable = _FakeCodex(repo, pid=4242)
    unreadable.info["cwd"] = None
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: [unreadable])

    assert _run(auto=True) == []

    _assert_session_active()
    task = _assert_still_parked(session)
    assert task.codex_orphan_rescan_next_eligible_at == _NOW + timedelta(
        seconds=_LIVE_WRITER_RESCAN_BACKOFF_SECONDS
    )
    assert unreadable.signals == []
    assert _completed_events("test-reparks-inconclusive-completed") == []
    assert _requeued_events("test-reparks-inconclusive-requeued") == []


def test_row_still_in_backoff_window_is_not_rescanned(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inside its backoff window the row costs no process-table scan at all;
    once the window elapses (``now`` equal to it) the scan runs again."""
    eligible_at = _NOW + timedelta(seconds=60)
    _, session = _seed_parked(
        tmp_config_dir, tmp_path, make_git_repo, rescan_at=eligible_at
    )
    calls = _spy_process_iter(monkeypatch)
    # A clean worktree with no writer would requeue on a real scan, so an
    # untouched row proves the scan was skipped, not merely inconclusive.

    assert _run(auto=True) == []

    assert calls == []
    _assert_session_active()
    task = _assert_still_parked(session)
    assert task.codex_orphan_rescan_next_eligible_at == eligible_at

    assert _run(auto=True, now=eligible_at) == [_TICKET]

    # Two scans for one due row (#2563): the lockless pre-pass scans before it
    # captures the probe, and the in-lock sweep re-scans before consuming it.
    assert len(calls) == 2
    assert _task().status is QueueItemStatus.PENDING


def test_no_writer_but_reap_policy_not_auto_closes_session_leaves_park(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0006: the session closes (no writer is left to race), but without
    ``auto`` the row stays parked. The closed-but-not-requeued row is excluded
    from the return list."""
    _, session = _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    _no_codex_process(monkeypatch)

    assert _run(auto=False) == []

    _assert_session_closed()
    assert _completed_events("test-reparks-signal-only-completed") == [
        _close_audit(
            session,
            disposition="parked",
            detail=_PARK_REASON_REAP_POLICY_NOT_AUTO,
        )
    ]
    _assert_left_parked_and_unlinked()
    assert _requeued_events("test-reparks-signal-only-requeued") == []


def test_no_writer_but_dirty_worktree_closes_session_leaves_park(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, session = _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    (repo / "extra.txt").write_text("stray\n")
    _no_codex_process(monkeypatch)

    assert _run(auto=True) == []

    _assert_session_closed()
    assert _completed_events("test-reparks-dirty-completed") == [
        _close_audit(session, disposition="parked", detail=_PARK_REASON_DIRTY_WORKTREE)
    ]
    _assert_left_parked_and_unlinked()
    assert _requeued_events("test-reparks-dirty-requeued") == []


@pytest.mark.parametrize("auto", [True, False])
def test_session_already_closed_reruns_clean_gate_and_requeues(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    *,
    auto: bool,
) -> None:
    """Crash recovery: a prior tick closed the session but died before the row
    write. The session is not closed twice, but the clean-requeue gate still
    decides the row, and the linkage is cleared either way."""
    _, session = _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    state = load_state()
    state.sessions[0].status = SessionStatus.COMPLETED
    state.sessions[0].completed_reason = CompletionReason.CRASHED
    state.sessions[0].completed_at = _NOW
    save_state(state)
    _no_codex_process(monkeypatch)

    assert _run(auto=auto) == ([_TICKET] if auto else [])

    assert _completed_events(f"test-reparks-crash-recovery-{auto}") == []
    assert _session().completed_at == _NOW
    if auto:
        task = _task()
        assert task.status is QueueItemStatus.PENDING
        assert task.codex_orphan_session_id is None
        assert _requeued_events(f"test-reparks-crash-requeued-{auto}") == [
            _requeue_payload(session)
        ]
    else:
        _assert_left_parked_and_unlinked()
        assert _requeued_events(f"test-reparks-crash-requeued-{auto}") == []


def test_orphan_session_record_gone_clears_linkage_without_side_effects(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing left to close or re-scan: drop the stale link, touch nothing else."""
    _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    save_state(CwState(sessions=[]))
    calls = _spy_process_iter(monkeypatch)

    assert _run(auto=True) == []

    assert calls == []
    _assert_left_parked_and_unlinked()
    assert _completed_events("test-reparks-gone-completed") == []
    assert _requeued_events("test-reparks-gone-requeued") == []
    attention = read_events(
        consumer="test-reparks-gone-attention",
        event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
    )
    assert attention == []


@pytest.mark.parametrize(
    ("surface_bound_at", "parked_at", "expect_stale"),
    [
        (_NOW, _PARKED_AT, True),
        (_PARKED_AT - timedelta(minutes=5), _PARKED_AT, False),
        (_NOW, None, True),
    ],
)
def test_session_resumed_after_the_park_is_never_closed(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    *,
    surface_bound_at: datetime,
    parked_at: datetime | None,
    expect_stale: bool,
) -> None:
    """The resume trigger keeps the session id, so a session resumed after the park
    is a live claude process, not the orphan: a codex-writer scan must never
    close it. Only the stale link is cleared. A resume that predates the park
    is part of the orphan's own history and does not stale the link."""
    _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    state = load_state()
    state.sessions[0].surface_bound_at = surface_bound_at
    save_state(state)
    store = load_dev_queue()
    store.tasks[0].completed_at = parked_at
    save_dev_queue(store)
    _no_codex_process(monkeypatch)

    assert _run(auto=True) == ([] if expect_stale else [_TICKET])

    if expect_stale:
        _assert_session_active()
        _assert_left_parked_and_unlinked()
        assert _completed_events(f"test-reparks-resumed-{parked_at}") == []
    else:
        _assert_session_closed()
        assert _task().status is QueueItemStatus.PENDING


def test_wrong_client_link_is_cleared_never_closed_or_requeued(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2307 review round 4: the linked session belongs to another client than
    the task — a wrong or stale link, never a park this row may act on. Only
    the link is cleared; the session (another client's live process) is never
    closed and the row never requeues. No process scan runs: the mismatch is
    caught before disposition is ever resolved."""
    _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    state = load_state()
    state.sessions[0].client = _OTHER_CLIENT
    save_state(state)
    calls = _spy_process_iter(monkeypatch)

    assert _run(auto=True) == []

    assert calls == []
    _assert_session_active()
    _assert_left_parked_and_unlinked()
    assert _completed_events("test-reparks-wrong-client-completed") == []
    assert _requeued_events("test-reparks-wrong-client-requeued") == []


def test_row_without_linkage_field_is_ignored(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only live-writer/inconclusive-scan parks carry the link; any other
    BLOCKED_ON_USER row is out of scope and never scanned."""
    _seed_parked(tmp_config_dir, tmp_path, make_git_repo, linked=False)
    calls = _spy_process_iter(monkeypatch)

    assert _run(auto=True) == []

    assert calls == []
    _assert_session_active()
    task = _task()
    assert task.status is QueueItemStatus.BLOCKED_ON_USER
    assert task.disposition == CODEX_ORPHANED_AT_BOOT_DISPOSITION
    assert task.codex_orphan_session_id is None


def test_row_for_an_unknown_client_is_skipped(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client since removed from clients.yaml cannot be policy-resolved."""
    _, session = _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    (tmp_config_dir / ".config" / "cw" / "clients.yaml").write_text("clients: {}\n")
    calls = _spy_process_iter(monkeypatch)

    assert _run(auto=True) == []

    assert calls == []
    _assert_session_active()
    task = _assert_still_parked(session)
    assert task.codex_orphan_rescan_next_eligible_at is None


def _seed_two_client_parks(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    *,
    lane_policies: dict[str, ReapPolicy],
) -> dict[str, Session]:
    """One clean, writer-gone-eligible live-writer park per client.

    Both rows share a ticket id on purpose (ticket numbering is per-client),
    so only ``client`` tells them apart. Each client's default lane declares
    its own ``reap_policy`` from *lane_policies*. Returns sessions by client.
    """
    workspace = tmp_path / "ws"
    workspace.mkdir()
    write_clients_yaml(
        *review_backend_clients(
            workspace,
            "codex",
            names=tuple(lane_policies),
            lane_reap_policies=lane_policies,
        )
    )
    sessions: dict[str, Session] = {}
    tasks: list[TicketTask] = []
    for client in lane_policies:
        repo = make_git_repo(f"wt-{client}")
        session = _mk_headless_daemon_session(
            f"sess-{client}", repo, _STARTED_AT
        ).model_copy(update={"client": client, "name": f"{client}/auto-dev/{_TICKET}"})
        commit_tracked_file(repo, ".claude/cw-context.json", '{"headless": true}')
        tasks.append(
            TicketTask(
                ticket_id=_TICKET,
                client=client,
                stage=Stage.REVIEW,
                status=QueueItemStatus.BLOCKED_ON_USER,
                disposition=CODEX_ORPHANED_AT_BOOT_DISPOSITION,
                completed_at=_PARKED_AT,
                stage_base_ref=git_in(repo, "rev-parse", "HEAD"),
                codex_orphan_session_id=session.id,
            )
        )
        (repo / ".claude" / "review-verdict.md").write_text("verdict text\n")
        sessions[client] = session
    save_state(CwState(sessions=list(sessions.values())))
    save_dev_queue(DevQueueStore(tasks=tasks))
    return sessions


def _task_for(client: str) -> TicketTask:
    return next(t for t in load_dev_queue().tasks if t.client == client)


def _session_for(client: str) -> Session:
    return next(s for s in load_state().sessions if s.client == client)


def _event_clients(consumer: str) -> list[object]:
    return [
        payload["client"]
        for payload in _completed_events(f"{consumer}-completed")
        + _requeued_events(f"{consumer}-requeued")
    ]


def test_a_tick_scoped_to_one_client_never_touches_another_clients_park(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2307 review round 1: the sweep acts only on the clients the reconcile
    tick passes it. Both parks are requeue-eligible under ``auto``, so the
    out-of-scope client's row surviving untouched proves the scope, not a
    policy, held it back."""
    sessions = _seed_two_client_parks(
        tmp_config_dir,
        tmp_path,
        make_git_repo,
        lane_policies={_CLIENT: ReapPolicy.AUTO, _OTHER_CLIENT: ReapPolicy.AUTO},
    )
    _no_codex_process(monkeypatch)
    scope = {name: cfg for name, cfg in load_clients().items() if name == _CLIENT}
    probes = _capture(auto=True, clients=scope)

    with sessions_lock():
        requeued = run_codex_live_writer_reparks(
            now=_NOW, config=_config(auto=True), clients=scope, probes=probes
        )

    assert requeued == [_TICKET]
    assert _session_for(_CLIENT).status in TERMINAL_SESSION_STATUSES
    assert _task_for(_CLIENT).status is QueueItemStatus.PENDING
    other_session = _session_for(_OTHER_CLIENT)
    assert other_session.status is SessionStatus.ACTIVE
    assert other_session.completed_at is None
    other = _task_for(_OTHER_CLIENT)
    assert other.status is QueueItemStatus.BLOCKED_ON_USER
    assert other.disposition == CODEX_ORPHANED_AT_BOOT_DISPOSITION
    assert other.codex_orphan_session_id == sessions[_OTHER_CLIENT].id
    assert other.codex_orphan_rescan_next_eligible_at is None
    assert _event_clients("test-reparks-scoped") == [_CLIENT, _CLIENT]


@pytest.mark.parametrize("global_auto", [True, False])
def test_each_clients_own_lane_policy_governs_its_own_row(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    *,
    global_auto: bool,
) -> None:
    """#2307 review round 1: ``reap_policy`` resolves per row from that row's
    own client and lane, never from the tick's global config. Whichever way
    the global policy points, the ``auto`` lane's row requeues and the
    ``signal_only`` lane's row stays parked. Both sessions close: the writer
    is gone from each worktree, and closing needs no reap authority."""
    sessions = _seed_two_client_parks(
        tmp_config_dir,
        tmp_path,
        make_git_repo,
        lane_policies={
            _CLIENT: ReapPolicy.AUTO,
            _OTHER_CLIENT: ReapPolicy.SIGNAL_ONLY,
        },
    )
    _no_codex_process(monkeypatch)
    probes = _capture(auto=global_auto)

    with sessions_lock():
        requeued = run_codex_live_writer_reparks(
            now=_NOW,
            config=_config(auto=global_auto),
            clients=load_clients(),
            probes=probes,
        )

    assert requeued == [_TICKET]
    assert _task_for(_CLIENT).status is QueueItemStatus.PENDING
    other = _task_for(_OTHER_CLIENT)
    assert other.status is QueueItemStatus.BLOCKED_ON_USER
    assert other.disposition == CODEX_ORPHANED_AT_BOOT_DISPOSITION
    assert other.codex_orphan_session_id is None
    for client in (_CLIENT, _OTHER_CLIENT):
        assert _session_for(client).status in TERMINAL_SESSION_STATUSES
    consumer = f"test-reparks-per-row-{global_auto}"
    assert {
        (p["client"], p["disposition"], p["detail"])
        for p in _completed_events(f"{consumer}-completed")
    } == {
        (_CLIENT, "requeued", CODEX_ORPHAN_CLEAN_REQUEUE_REASON),
        (_OTHER_CLIENT, "parked", _PARK_REASON_REAP_POLICY_NOT_AUTO),
    }
    assert [
        (p["client"], p["session_id"]) for p in _requeued_events(f"{consumer}-requeued")
    ] == [(_CLIENT, sessions[_CLIENT].id)]


@pytest.mark.parametrize(
    "disposition",
    [
        None,
        _OrphanDisposition(
            should_requeue=False,
            reason=_PARK_REASON_PROCESS_SCAN_INCONCLUSIVE,
            close_session=False,
        ),
        _OrphanDisposition(
            should_requeue=True, reason=CODEX_ORPHAN_CLEAN_REQUEUE_REASON
        ),
    ],
)
def test_act_skips_a_row_that_changed_since_detect(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    *,
    disposition: _OrphanDisposition | None,
) -> None:
    """Every act arm re-verifies the row under the dev-queue lock: a row the
    operator unblocked since detect (or now linked to another session) is left
    alone, and its session is not closed on the stale decision."""
    _, session = _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    # The row links the live session; the stale candidate names another one.
    candidate = _ReparkCandidate(
        ticket_id=_TICKET,
        client=_CLIENT,
        orphan_session_id="sess-superseded",
        stage=Stage.REVIEW,
        disposition=disposition,
        stale_reason="gone" if disposition is None else None,
    )

    with sessions_lock():
        assert _act_on_live_writer_repark_candidates([candidate], now=_NOW) == []

    _assert_session_active()
    task = _assert_still_parked(session)
    assert task.codex_orphan_rescan_next_eligible_at is None
    assert _completed_events("test-reparks-stale-completed") == []
    assert _requeued_events("test-reparks-stale-requeued") == []


def test_closing_a_session_that_vanished_since_detect_still_decides_the_row(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
) -> None:
    """The session record was removed between detect and act: there is nothing
    to close, so no audit event, but the row's decision still lands."""
    _, session = _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    save_state(CwState(sessions=[]))
    candidate = _ReparkCandidate(
        ticket_id=_TICKET,
        client=_CLIENT,
        orphan_session_id=session.id,
        stage=Stage.REVIEW,
        disposition=_OrphanDisposition(
            should_requeue=False, reason=_PARK_REASON_REAP_POLICY_NOT_AUTO
        ),
    )

    with sessions_lock():
        assert _act_on_live_writer_repark_candidates([candidate], now=_NOW) == []

    assert _completed_events("test-reparks-vanished-completed") == []
    _assert_left_parked_and_unlinked()


def test_session_resumed_between_detect_and_act_is_never_closed(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
) -> None:
    """#2307 review round 4: detect's decision can go stale before act runs
    under lock. A resume landing after detect but before act is re-checked
    against the freshly reloaded record and left alone — never closed, never
    requeued — exactly as a resume caught at detect time already is."""
    _, session = _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    candidate = _ReparkCandidate(
        ticket_id=_TICKET,
        client=_CLIENT,
        orphan_session_id=session.id,
        stage=Stage.REVIEW,
        disposition=_OrphanDisposition(
            should_requeue=True, reason=CODEX_ORPHAN_CLEAN_REQUEUE_REASON
        ),
    )
    state = load_state()
    state.sessions[0].surface_bound_at = _NOW
    save_state(state)

    with sessions_lock():
        assert _act_on_live_writer_repark_candidates([candidate], now=_NOW) == []

    _assert_session_active()
    _assert_left_parked_and_unlinked()
    assert _completed_events("test-reparks-resumed-between-completed") == []
    assert _requeued_events("test-reparks-resumed-between-requeued") == []


def test_dispatch_tick_reconciles_a_live_writer_park(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end: the real boot pass parks a live-writer orphan and links it;
    the writer then exits and one ordinary reconcile() tick — no second boot —
    closes the session and requeues the row."""
    orchestrator_config_file().parent.mkdir(parents=True, exist_ok=True)
    orchestrator_config_file().write_text("reap_policy: auto\n")
    _seed_clean_codex_orphan(tmp_config_dir, tmp_path, make_git_repo)
    # A roster that reports this session live: no daemon-outage short-circuit
    # and no phantom sweep acting on the session ahead of the new sweep.
    state = load_state()
    state.sessions[0].surface_ref = "livesess"
    save_state(state)
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "livesess-0000-0000-0000-000000000000"}],
    )
    monkeypatch.setattr(
        "cw.reconcile._deps.pr_is_merged_for_ticket",
        lambda _tid, **_kw: (False, True),
    )
    _live_writer(monkeypatch, 4242)

    assert reap_orphaned_codex_sessions_at_boot() == 1

    session = _session()
    _assert_session_active()
    parked = _assert_still_parked(session)
    assert parked.codex_orphan_rescan_next_eligible_at is None

    _no_codex_process(monkeypatch)
    git_calls = _record_git_lock_state(monkeypatch)
    reconcile()

    # #2563: the clean check's git ran in reconcile()'s lockless pre-pass.
    assert git_calls
    assert all(lock_free for _, lock_free in git_calls)
    _assert_session_closed()
    task = _task()
    assert task.status is QueueItemStatus.PENDING
    assert task.codex_orphan_session_id is None
    completed = _completed_events("test-reparks-e2e-completed")
    assert [c["reason"] for c in completed] == [CODEX_ORPHAN_CLOSE_REASON_AT_RECONCILE]
    assert _requeued_events("test-reparks-e2e-requeued") == [_requeue_payload(session)]


def test_still_live_writer_rescan_never_repages_the_operator(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rescan never re-parks: across repeated eligible rescans a still-live
    writer emits no fresh SESSION_NEEDS_ATTENTION and no reap proposal, so the
    operator is not re-paged every tick; only the backoff advances."""
    _, session = _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    _live_writer(monkeypatch, 4242)
    later = _NOW + timedelta(seconds=_LIVE_WRITER_RESCAN_BACKOFF_SECONDS)

    _run(auto=True)
    _run(auto=True, now=later)

    for event_type in (
        OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        OrchestratorEventType.SESSION_REAP_PROPOSED,
    ):
        assert (
            read_events(
                consumer=f"test-reparks-repage-{event_type}", event_types=[event_type]
            )
            == []
        )
    task = _assert_still_parked(session)
    assert task.codex_orphan_rescan_next_eligible_at == later + timedelta(
        seconds=_LIVE_WRITER_RESCAN_BACKOFF_SECONDS
    )


# --------------------------------------------------------------------------- #
# Lockless clean probe (#2563): git runs in the pre-pass, the in-lock sweep
# only consumes it, and an unusable probe defers the row to the next tick.
# --------------------------------------------------------------------------- #


def test_requeue_runs_its_git_before_the_lock_never_under_it(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    _no_codex_process(monkeypatch)
    git_calls = _record_git_lock_state(monkeypatch)

    assert _run(auto=True) == [_TICKET]

    assert {subcommand for subcommand, _ in git_calls} == {"status", "rev-parse"}
    assert all(lock_free for _, lock_free in git_calls)


def _restamp_base_ref() -> None:
    store = load_dev_queue()
    store.tasks[0].stage_base_ref = "0" * 40
    save_dev_queue(store)


@pytest.mark.parametrize("unusable", ["missing", "stale", "restamped"])
def test_unusable_probe_leaves_the_row_for_the_next_tick(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    unusable: str,
) -> None:
    """Fail closed by deferring: no requeue, no close, no backoff stamp, no
    event, only a warning; the in-lock sweep never falls back to live git."""
    _, session = _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    _no_codex_process(monkeypatch)
    probes = None if unusable == "missing" else _capture(auto=True)
    if unusable == "restamped":
        _restamp_base_ref()
    git_calls = _record_git_lock_state(monkeypatch)
    clock = (
        freeze_time(datetime.now(UTC) + timedelta(seconds=CLEAN_PROBE_MAX_AGE_SECONDS))
        if unusable == "stale"
        else contextlib.nullcontext()
    )

    with clock, caplog.at_level(logging.WARNING, logger=codex_reparks.__name__):
        assert _sweep(probes) == []

    assert git_calls == []
    _assert_session_active()
    task = _assert_still_parked(session)
    assert task.codex_orphan_rescan_next_eligible_at is None
    assert _completed_events(f"test-reparks-defer-{unusable}-completed") == []
    assert _requeued_events(f"test-reparks-defer-{unusable}-requeued") == []
    assert f"{_CLIENT}/{_TICKET}'s orphan session {session.id}" in caplog.text
    assert "no usable clean probe" in caplog.text


def test_a_deferred_row_requeues_once_the_next_tick_captures(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    _no_codex_process(monkeypatch)

    assert _sweep(None) == []
    assert _run(auto=True) == [_TICKET]

    _assert_session_closed()
    assert _task().status is QueueItemStatus.PENDING


def test_live_writer_rescan_needs_no_probe(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live writer parks before git is reached, so a missing probe is moot:
    the backoff is stamped exactly as before."""
    _, session = _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    _live_writer(monkeypatch, 4242)

    assert _sweep(None) == []

    _assert_session_active()
    task = _assert_still_parked(session)
    assert task.codex_orphan_rescan_next_eligible_at == _NOW + timedelta(
        seconds=_LIVE_WRITER_RESCAN_BACKOFF_SECONDS
    )


def test_capture_with_a_spent_budget_records_nothing_and_does_not_raise(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_parked(tmp_config_dir, tmp_path, make_git_repo)
    _no_codex_process(monkeypatch)
    clock = {"now": 0.0}
    monkeypatch.setattr(codex_boot, "monotonic", lambda: clock["now"])
    probes = CleanProbes(budget_seconds=1.0)
    clock["now"] = 2.0
    git_calls = _record_git_lock_state(monkeypatch)

    capture_repark_probes(
        load_state(),
        load_dev_queue().tasks,
        now=_NOW,
        clients=load_clients(),
        config=_config(auto=True),
        probes=probes,
    )

    assert probes.captured_keys == frozenset()
    assert git_calls == []
