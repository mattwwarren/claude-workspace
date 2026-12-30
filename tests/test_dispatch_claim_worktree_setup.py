"""The per-client ``worktree_setup`` step dispatch runs before a spawn (#4445).

Real subprocesses throughout (``sys.executable -c``). The claim-level tests
claim a real queue row and drive ``_spawn_claimed_task`` with a fake daemon.
"""

from __future__ import annotations

import logging
import sys
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

import cw.worktree_setup as core_mod
from cw.declared_command import CommandOutcome, run_declared_command
from cw.dev_queue import (
    add_ticket,
    cancel_ticket,
    dev_queue_lock,
    load_dev_queue,
    requeue_ticket,
    save_dev_queue,
)
from cw.dev_queue.dispositions import (
    HOLD_DISPOSITIONS,
    WORKTREE_SETUP_FAILED_DISPOSITION,
)
from cw.dispatch.claim import _claim_next_pending, _spawn_claimed_task
from cw.dispatch.claim import worktree_setup as setup_mod
from cw.dispatch.claim.outcome import _park_streak, reset_park_streak
from cw.events import read_events
from cw.exceptions import WorktreeError, WorktreeSetupError
from cw.models import OrchestratorEventType, QueueItemStatus
from cw.native_daemon import FakeNativeDaemonClient
from tests._clients_yaml import write_clients_yaml
from tests._shared.session_seeding import _make_ticket_task
from tests._shared.setup_commands import _append, _order, _py

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.declared_command import CommandWatch
    from cw.dispatch.claim.outcome import _SpawnOutcome
    from cw.models import ClientConfig, OrchestratorConfig, TicketTask

_CLIENT = "test-client"
_TICKET = "T-9"
_PRINTED = "hunter2-token"


class _RecordingDaemon(FakeNativeDaemonClient):
    """Remembers what setup had already done when the worker was spawned."""

    def __init__(self) -> None:
        super().__init__()
        self.order_at_spawn: list[str] = []

    def spawn_bg(
        self,
        *,
        cwd: Path,
        prompt: str,
        extra_args: list[str] | None = None,
        permission_mode: str | None = None,
    ) -> str:
        self.order_at_spawn = _order(cwd)
        return super().spawn_bg(
            cwd=cwd,
            prompt=prompt,
            extra_args=extra_args,
            permission_mode=permission_mode,
        )


class _Claim:
    """One client with a claimed row whose worktree is a plain git repo."""

    def __init__(
        self,
        client: ClientConfig,
        config: OrchestratorConfig,
        worktree: Path,
    ) -> None:
        self.client = client
        self.config = config
        self.worktree = worktree
        self.daemon = _RecordingDaemon()

    def configure(self, *commands: list[str]) -> None:
        self.client = self.client.model_copy(update={"worktree_setup": list(commands)})

    def claim(self) -> TicketTask:
        task, _skipped = _claim_next_pending(
            _CLIENT, lane="default", client=self.client, config=self.config
        )
        assert task is not None
        return task

    def spawn(self, task: TicketTask) -> _SpawnOutcome:
        return _spawn_claimed_task(
            task,
            self.client,
            resolved_native_daemon=self.daemon,
            parent=None,
            emit=None,
        )

    @property
    def marker(self) -> Path:
        return self.worktree / ".cw" / "worktree-setup.done"

    @property
    def log(self) -> Path:
        return self.worktree / ".cw" / "worktree-setup.log"

    def order(self) -> list[str]:
        return _order(self.worktree)


@pytest.fixture
def claim(
    sample_client_config: ClientConfig,
    simple_config: OrchestratorConfig,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> _Claim:
    worktree = make_git_repo("ticket-wt")
    write_clients_yaml(sample_client_config)
    add_ticket(_make_ticket_task(ticket_id=_TICKET))
    monkeypatch.setattr(
        "cw.dispatch.claim.spawn.create_worktree", lambda *_a, **_kw: worktree
    )
    return _Claim(sample_client_config, simple_config, worktree)


def _row() -> TicketTask:
    (row,) = load_dev_queue().tasks
    return row


def _attention() -> list[dict[str, object]]:
    events = read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
    return [event.payload for event in events]


def _during_setup(
    monkeypatch: pytest.MonkeyPatch, action: Callable[[], None], returncode: int
) -> list[TicketTask]:
    """Replace the command with *action*; return the row snapshot it leaves."""
    snapshots: list[TicketTask] = []

    def _run(_argv: list[str], **_kw: object) -> CommandOutcome:
        action()
        snapshots.append(_row())
        return CommandOutcome(returncode, "")

    monkeypatch.setattr(core_mod, "run_declared_command", _run)
    return snapshots


def _cancel() -> None:
    cancel_ticket(_TICKET, _CLIENT)


def _reclaim() -> None:
    """Another process reverted the row and claimed it again."""
    with dev_queue_lock():
        store = load_dev_queue()
        (row,) = store.tasks
        assert row.claimed_at is not None
        row.attempts += 1
        row.claimed_at += timedelta(seconds=90)
        save_dev_queue(store)


# --- configured off --------------------------------------------------------


def test_unset_setting_runs_nothing_and_spawns(
    claim: _Claim, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(
        core_mod, "run_declared_command", lambda *a, **_kw: calls.append(a)
    )
    monkeypatch.setattr(
        setup_mod, "load_dev_queue", lambda: pytest.fail("extra row read")
    )

    outcome = claim.spawn(claim.claim())

    assert outcome.spawned
    assert calls == []
    assert not list(claim.worktree.glob(".cw/worktree-setup.*"))


# --- success and the marker ------------------------------------------------


def test_commands_run_in_order_in_the_worktree_before_the_spawn(claim: _Claim) -> None:
    claim.configure(_append("one:"), _append("two:"))

    outcome = claim.spawn(claim.claim())

    assert outcome.spawned
    assert claim.daemon.order_at_spawn == [
        f"one:{claim.worktree}",
        f"two:{claim.worktree}",
    ]
    assert claim.marker.is_file()
    assert _row().status == QueueItemStatus.RUNNING


def test_second_run_is_skipped_until_the_commands_change(claim: _Claim) -> None:
    claim.configure(_append("one:"))
    task = claim.claim()

    setup_mod.run_worktree_setup(task, claim.client, claim.worktree)
    setup_mod.run_worktree_setup(task, claim.client, claim.worktree)
    assert len(claim.order()) == 1

    claim.configure(_append("changed:"))
    setup_mod.run_worktree_setup(task, claim.client, claim.worktree)
    assert claim.order() == [f"one:{claim.worktree}", f"changed:{claim.worktree}"]


def test_a_skipped_run_does_not_re_check_the_claim(
    claim: _Claim, monkeypatch: pytest.MonkeyPatch
) -> None:
    claim.configure(_append("one:"))
    task = claim.claim()
    setup_mod.run_worktree_setup(task, claim.client, claim.worktree)
    monkeypatch.setattr(
        setup_mod, "load_dev_queue", lambda: pytest.fail("extra row read")
    )

    setup_mod.run_worktree_setup(task, claim.client, claim.worktree)

    assert len(claim.order()) == 1


def test_a_failed_change_drops_the_old_marker(claim: _Claim) -> None:
    """Restoring the old commands after a failed change must set up again."""
    claim.configure(_append("one:"))
    task = claim.claim()
    setup_mod.run_worktree_setup(task, claim.client, claim.worktree)

    claim.configure(_py("raise SystemExit(1)"))
    with pytest.raises(WorktreeSetupError):
        setup_mod.run_worktree_setup(task, claim.client, claim.worktree)
    claim.configure(_append("one:"))
    setup_mod.run_worktree_setup(task, claim.client, claim.worktree)

    assert len(claim.order()) == 2


def test_child_environment_has_no_git_variables(
    claim: _Claim, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "decoy"))
    monkeypatch.setenv("CW_SETUP_PROBE", "kept")
    claim.configure(
        _py("import os; print(os.environ.get('GIT_DIR'), os.environ['CW_SETUP_PROBE'])")
    )

    setup_mod.run_worktree_setup(claim.claim(), claim.client, claim.worktree)

    assert claim.log.read_text(encoding="utf-8") == "None kept\n"


def test_commands_have_no_timeout_and_no_queue_lock(
    claim: _Claim, monkeypatch: pytest.MonkeyPatch
) -> None:
    timeouts: list[float | None] = []

    def _run(
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        timeout: float | None,
        watch: CommandWatch,
    ) -> CommandOutcome:
        timeouts.append(timeout)
        with dev_queue_lock():  # re-entry raises if setup held it
            pass
        return run_declared_command(
            argv, cwd=cwd, env=env, timeout=timeout, watch=watch
        )

    monkeypatch.setattr(core_mod, "run_declared_command", _run)
    claim.configure(_append("one:"))

    setup_mod.run_worktree_setup(claim.claim(), claim.client, claim.worktree)

    assert timeouts == [None]


# --- failure parks ---------------------------------------------------------


def test_nonzero_exit_parks_uncharged_and_spawns_nothing(
    claim: _Claim, caplog: pytest.LogCaptureFixture
) -> None:
    reset_park_streak()
    claim.configure(_append("one:"), _py("raise SystemExit(7)"), _append("three:"))
    task = claim.claim()

    outcome = claim.spawn(task)

    assert claim.order() == [f"one:{claim.worktree}"]
    assert not claim.marker.exists()
    assert claim.daemon.spawn_calls == []
    row = _row()
    assert row.status == QueueItemStatus.BLOCKED_ON_USER
    assert row.disposition == WORKTREE_SETUP_FAILED_DISPOSITION
    assert row.blocked_reason is None
    assert row.session_id is None
    assert row.attempts == task.attempts == 1
    assert row.unproductive_attempts == 0
    assert row.spawn_error_count == 0
    # Neither flag, so the lane circuit breaker never counts the park.
    assert not outcome.spawned
    assert not outcome.spawn_error
    assert outcome.capability_parked
    assert _park_streak == [0]
    assert f"parking {_CLIENT}/{_TICKET}" in caplog.text


def test_missing_binary_parks_the_same_way(claim: _Claim, tmp_path: Path) -> None:
    missing = str(tmp_path / "no-such-binary")
    claim.configure([missing])

    outcome = claim.spawn(claim.claim())

    assert _row().disposition == WORKTREE_SETUP_FAILED_DISPOSITION
    assert claim.daemon.spawn_calls == []
    assert not outcome.spawn_error
    (payload,) = _attention()
    assert f"command 1/1 ({missing}) did not run" in str(payload["breadcrumbs"])


@pytest.mark.parametrize("blocked", [".cw", ".cw/worktree-setup.done"])
def test_unwritable_marker_or_log_directory_parks(claim: _Claim, blocked: str) -> None:
    path = claim.worktree / blocked
    if blocked == ".cw":
        path.write_text("a file, not a directory", encoding="utf-8")
    else:
        path.mkdir(parents=True)
    claim.configure(_append("one:"))

    claim.spawn(claim.claim())

    assert claim.daemon.spawn_calls == []
    assert _row().disposition == WORKTREE_SETUP_FAILED_DISPOSITION
    (payload,) = _attention()
    assert "worktree_setup files under" in str(payload["breadcrumbs"])


def test_breadcrumbs_name_the_command_and_never_its_output(
    claim: _Claim, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    claim.configure(
        _append("one:"), _py(f"print({_PRINTED!r}, flush=True); raise SystemExit(3)")
    )

    claim.spawn(claim.claim())

    assert _PRINTED in claim.log.read_text(encoding="utf-8")
    (payload,) = _attention()
    assert payload["paused_status"] == WORKTREE_SETUP_FAILED_DISPOSITION
    assert payload["breadcrumbs"] == (
        f"worktree_setup command 2/2 ({sys.executable}) exit 3; output in {claim.log}"
    )
    assert _PRINTED not in str(payload)
    assert _PRINTED not in caplog.text


@pytest.mark.parametrize("exit_code", [0, 4])
def test_start_and_completion_are_logged(
    claim: _Claim, caplog: pytest.LogCaptureFixture, exit_code: int
) -> None:
    caplog.set_level(logging.INFO, logger="cw.dispatch")
    claim.configure(_py(f"raise SystemExit({exit_code})"))

    claim.spawn(claim.claim())

    infos = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and "worktree_setup" in r.getMessage()
    ]
    assert len(infos) == 2
    start, done = infos
    for part in (f"{_CLIENT}/{_TICKET}", "1/1", sys.executable, str(claim.log)):
        assert part in start
    assert "pgid=" in start
    assert f"{_CLIENT}/{_TICKET}" in done
    assert f"exit={exit_code}" in done
    assert "elapsed=" in done


def test_requeue_after_a_failure_runs_setup_again(claim: _Claim) -> None:
    claim.configure(_append("one:"), _py("open('fixed.txt').close()"))
    claim.spawn(claim.claim())
    assert _row().status == QueueItemStatus.BLOCKED_ON_USER

    (claim.worktree / "fixed.txt").touch()
    requeue_ticket(_TICKET, _CLIENT)
    outcome = claim.spawn(claim.claim())

    assert outcome.spawned
    assert len(claim.order()) == 2


def test_failure_disposition_is_not_a_hold_and_not_a_worktree_error() -> None:
    assert WORKTREE_SETUP_FAILED_DISPOSITION not in HOLD_DISPOSITIONS
    # The lane breaker counts WorktreeError on its own counter.
    assert not issubclass(WorktreeSetupError, WorktreeError)


# --- the claim was lost while setup ran --------------------------------------


@pytest.mark.parametrize("returncode", [0, 1])
@pytest.mark.parametrize("action", [_cancel, _reclaim])
def test_lost_claim_spawns_nothing_and_leaves_the_row(
    claim: _Claim,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    action: Callable[[], None],
    returncode: int,
) -> None:
    claim.configure(["setup"])
    task = claim.claim()
    snapshots = _during_setup(monkeypatch, action, returncode)

    outcome = claim.spawn(task)

    assert claim.daemon.spawn_calls == []
    assert [_row()] == snapshots
    assert _row().session_id is None
    assert _attention() == []
    assert not outcome.spawned
    assert not outcome.spawn_error
    assert not outcome.capability_parked
    assert f"{_CLIENT}/{_TICKET} was cancelled or claimed again" in caplog.text


@pytest.mark.parametrize("field", ["attempts", "claimed_at", "session_id"])
def test_each_claim_field_alone_loses_the_claim(
    claim: _Claim, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    def _change() -> None:
        with dev_queue_lock():
            store = load_dev_queue()
            (row,) = store.tasks
            assert row.claimed_at is not None
            changed: dict[str, object] = {
                "attempts": row.attempts + 1,
                "claimed_at": row.claimed_at + timedelta(seconds=1),
                "session_id": "someone-else",
            }
            store.tasks[0] = row.model_copy(update={field: changed[field]})
            save_dev_queue(store)

    claim.configure(["setup"])
    task = claim.claim()
    snapshots = _during_setup(monkeypatch, _change, 0)

    claim.spawn(task)

    assert claim.daemon.spawn_calls == []
    assert [_row()] == snapshots
