"""Tests for the detached repair job's slots, launcher and harvest (#4269)."""

from __future__ import annotations

import contextlib
import fcntl
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil
import pytest

from cw.events import read_events
from cw.exceptions import CwError
from cw.models import OrchestratorEventType
from cw.reconcile.review_recipes import repair_job
from cw.reconcile.review_recipes.changelog_repair import CHANGELOG_SPEC
from cw.reconcile.review_recipes.repair_engine import AttemptLatch
from cw.reconcile.review_recipes.repair_job import (
    LOCK_FILE,
    REQUEST_FILE,
    RESULT_FILE,
    SLOW_MARKER,
    harvest_repair_jobs,
    launch_repair_job,
    slot_dir,
    slot_key,
    slot_occupied,
    write_command,
)
from cw.repair_disposition import RepairDisposition as D
from tests._changelog_cut_helpers import BRANCH, TICKET
from tests._changelog_repair_helpers import (
    CLIENT,
    EXPECTED_SHA,
    NEW_SHA,
    PR_URL,
    attention,
    failed,
    make_client,
    make_repair_job,
    make_repair_request,
    make_repair_slot,
)
from tests._shared.process_liveness import wait_dead

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cw.models import ClientConfig
    from cw.reconcile.review_recipes.repair_engine import RepairJob

pytestmark = pytest.mark.platform_sensitive

_KEY = (CLIENT, TICKET, PR_URL)
_LANE = "default"


@pytest.fixture
def client(repair_workspace: Path) -> ClientConfig:
    return make_client(repair_workspace)


@pytest.fixture
def job(client: ClientConfig) -> RepairJob:
    return make_repair_job(client)


@pytest.fixture
def latch() -> AttemptLatch:
    return AttemptLatch()


def _harvest(latch: AttemptLatch) -> list[Any]:
    return harvest_repair_jobs({CHANGELOG_SPEC.recipe: latch})


@contextlib.contextmanager
def _held(slot: Path) -> Iterator[None]:
    """Hold *slot*'s lock from another open file description (a live job)."""
    with (slot / LOCK_FILE).open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen[bytes]]:
    """A live process in its own group: an orphaned job's command."""
    code = "import time; time.sleep(60)"
    proc = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
    try:
        yield proc
    finally:
        proc.kill()
        proc.wait()


# --- slots ---------------------------------------------------------------------


def test_two_clients_on_one_repository_share_a_slot(
    repair_workspace: Path, tmp_path: Path
) -> None:
    first = make_client(repair_workspace)
    second = make_client(repair_workspace).model_copy(update={"name": "other"})
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    assert slot_key(first) == slot_key(second)
    assert slot_key(first).startswith(f"{repair_workspace.name}-")
    assert slot_key(make_client(elsewhere)) != slot_key(first)


# --- launch --------------------------------------------------------------------


def test_launch_writes_the_request_and_hands_over_the_lock(
    job: RepairJob, client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    handed: list[tuple[Path, int]] = []

    def _spawn(slot: Path, fd: int) -> int:
        handed.append((slot, fd))
        return 4242

    monkeypatch.setattr(repair_job, "spawn_repair_worker", _spawn)

    assert launch_repair_job(job) == TICKET

    slot = slot_dir(slot_key(client))
    ((spawned_slot, _fd),) = handed
    assert spawned_slot == slot
    request = repair_job.read_request(slot)
    assert request.latch_key == _KEY
    assert request.branch == BRANCH
    assert request.slow_after_seconds == CHANGELOG_SPEC.slow_after_seconds(client)
    assert request.scratch.name == f"{CHANGELOG_SPEC.scratch_prefix}{TICKET}"
    assert slot_occupied(client)


def test_a_second_launch_is_skipped_while_running_or_unharvested(
    job: RepairJob, client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched: list[Path] = []
    monkeypatch.setattr(
        repair_job,
        "spawn_repair_worker",
        lambda slot, _fd: launched.append(slot) or 1,
    )
    slot = slot_dir(slot_key(client))
    slot.mkdir(parents=True)

    with _held(slot):
        assert launch_repair_job(job) is None
    assert launched == []

    assert launch_repair_job(job) == TICKET
    assert launch_repair_job(job) is None
    assert launched == [slot]


def test_a_launch_clears_the_previous_jobs_files(
    job: RepairJob, client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repair_job, "spawn_repair_worker", lambda _s, _fd: 1)
    slot = slot_dir(slot_key(client))
    slot.mkdir(parents=True)
    for name in (RESULT_FILE, SLOW_MARKER, repair_job.PUSH_FILE):
        (slot / name).write_text("{}", encoding="utf-8")

    launch_repair_job(job)

    assert sorted(path.name for path in slot.iterdir()) == [LOCK_FILE, REQUEST_FILE]


def test_a_spawn_oserror_removes_the_request_and_reraises(
    job: RepairJob, client: ClientConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _cannot(_slot: Path, _fd: int) -> int:
        msg = "fork failed"
        raise OSError(msg)

    monkeypatch.setattr(repair_job, "spawn_repair_worker", _cannot)

    with pytest.raises(OSError, match="fork failed"):
        launch_repair_job(job)

    assert not slot_occupied(client)


@pytest.mark.real_repair_worker
def test_spawn_repair_worker_passes_the_lock_to_a_detached_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    class _Proc:
        pid = 77

        def poll(self) -> None:
            return None

    def _launch(*args: Any, **kwargs: Any) -> _Proc:
        calls.append({"args": args, **kwargs})
        return _Proc()

    monkeypatch.setattr(repair_job, "_launch_logged_subprocess", _launch)
    monkeypatch.setattr(repair_job, "_CHILDREN", [])

    assert repair_job.spawn_repair_worker(tmp_path, 9) == _Proc.pid

    (call,) = calls
    slot, argv, _env, log = call["args"]
    assert slot == tmp_path
    assert argv == [
        sys.executable,
        "-P",
        "-m",
        repair_job.WORKER_MODULE,
        str(tmp_path),
        "9",
    ]
    assert log == Path(repair_job.JOB_LOG)
    assert call["pass_fds"] == (9,)
    assert len(repair_job._CHILDREN) == 1


# --- harvest: finished ---------------------------------------------------------


@pytest.mark.parametrize("saturate", [True, False])
def test_a_finished_job_feeds_the_latch_and_retires(
    job: RepairJob, latch: AttemptLatch, saturate: bool
) -> None:
    slot = make_repair_slot(make_repair_request(job), worker=11, result=saturate)

    assert _harvest(latch) == []

    assert latch.blocked(_KEY) is saturate
    assert not (slot / REQUEST_FILE).exists()
    assert (slot / RESULT_FILE).exists()
    assert failed() == []


def test_an_unknown_recipe_is_retired_without_a_latch(
    job: RepairJob, latch: AttemptLatch
) -> None:
    slot = make_repair_slot(
        make_repair_request(job, recipe="retired_recipe"), result=True
    )

    _harvest(latch)

    assert not (slot / REQUEST_FILE).exists()
    assert not latch.blocked(_KEY)


# --- harvest: lost -------------------------------------------------------------


def test_a_lost_job_before_the_push_is_transient(
    job: RepairJob, latch: AttemptLatch
) -> None:
    request = make_repair_request(job)
    slot = make_repair_slot(request, worker=321)

    (cleanup,) = _harvest(latch)

    (failure,) = failed()
    assert failure["disposition"] == D.JOB_LOST.value
    assert failure["recipe"] == CHANGELOG_SPEC.recipe
    assert failure["evidence_snapshot"]["expected_sha"] is None
    assert failure["error"].startswith(
        "repair job (pid 321) ended without writing a result; the job had not"
        " reached the push step, so nothing was disarmed or pushed."
    )
    assert str(slot / repair_job.JOB_LOG) in failure["error"]
    assert not latch.blocked(_KEY)
    assert not (slot / REQUEST_FILE).exists()
    assert cleanup.label == f"changelog_repair_cleanup:{CLIENT}:{TICKET}"


def test_a_lost_job_after_push_json_is_push_outcome_unknown(
    job: RepairJob, latch: AttemptLatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    removed: list[tuple[Path, Path, str]] = []
    monkeypatch.setattr(
        repair_job, "_remove_scratch", lambda *args: removed.append(args)
    )
    request = make_repair_request(job)
    make_repair_slot(request, push=(EXPECTED_SHA, NEW_SHA))

    (cleanup,) = _harvest(latch)

    (failure,) = failed()
    assert failure["disposition"] == D.PUSH_OUTCOME_UNKNOWN.value
    assert failure["evidence_snapshot"]["expected_sha"] == EXPECTED_SHA
    assert failure["evidence_snapshot"]["new_sha"] == NEW_SHA
    error = failure["error"]
    assert error.startswith("repair job ended without writing a result;")
    assert f"compare origin/{BRANCH} with expected_sha {EXPECTED_SHA}" in error
    assert f"(repaired head {NEW_SHA})" in error
    assert "is NOT re-armed by cw" in error
    assert PR_URL in error
    assert latch.blocked(_KEY)
    cleanup.run()
    assert removed == [(request.repo, request.scratch, request.label)]


def test_a_failed_event_write_keeps_the_slot_for_the_next_harvest(
    job: RepairJob, latch: AttemptLatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _inbox_locked(*_args: Any, **_kwargs: Any) -> None:
        msg = "inbox lock"
        raise CwError(msg)

    good = make_repair_slot(make_repair_request(job), name="good-00000001")
    bad_request = make_repair_request(job, ticket_id="GEN-9")
    bad = make_repair_slot(bad_request, name="bad-00000002")
    real = repair_job._emit_pr_action_failed

    def _emit(payload: dict[str, object], *, error: str, ticket_id: str) -> None:
        if ticket_id == "GEN-9":
            _inbox_locked()
        real(payload, error=error, ticket_id=ticket_id)

    monkeypatch.setattr(repair_job, "_emit_pr_action_failed", _emit)

    cleanups = _harvest(latch)

    assert len(cleanups) == 1
    assert not (good / REQUEST_FILE).exists()
    assert (bad / REQUEST_FILE).exists()
    assert [f["ticket_id"] for f in failed()] == [TICKET]


# --- harvest: orphaned and slow ------------------------------------------------


def test_an_orphaned_command_keeps_the_slot_and_signals_once(
    job: RepairJob, latch: AttemptLatch, sleeper: subprocess.Popen[bytes]
) -> None:
    started = psutil.Process(sleeper.pid).create_time()
    request = make_repair_request(job)
    slot = make_repair_slot(request, worker=55, command=(sleeper.pid, started, "x"))

    assert _harvest(latch) == []
    assert _harvest(latch) == []

    (page,) = attention()
    assert page["paused_status"] == "repair_job_slow"
    assert page["orphaned"] is True
    assert f"kill -TERM -- -{sleeper.pid}" in page["breadcrumbs"]
    assert (slot / REQUEST_FILE).exists()
    assert failed() == []
    assert sleeper.poll() is None


def test_an_orphan_after_a_slow_signal_is_still_signalled(
    job: RepairJob, latch: AttemptLatch, sleeper: subprocess.Popen[bytes]
) -> None:
    started = psutil.Process(sleeper.pid).create_time()
    slot = make_repair_slot(
        make_repair_request(job), command=(sleeper.pid, started, "x")
    )
    (slot / SLOW_MARKER).write_text("slow", encoding="utf-8")

    _harvest(latch)

    (page,) = attention()
    assert page["orphaned"] is True


def test_a_recycled_command_pid_reads_as_lost(
    job: RepairJob, latch: AttemptLatch, sleeper: subprocess.Popen[bytes]
) -> None:
    started = psutil.Process(sleeper.pid).create_time() - 1000.0
    make_repair_slot(make_repair_request(job), command=(sleeper.pid, started, "x"))

    _harvest(latch)

    (failure,) = failed()
    assert failure["disposition"] == D.JOB_LOST.value
    assert attention() == []


def test_a_dead_command_reads_as_lost(job: RepairJob, latch: AttemptLatch) -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    started = psutil.Process(proc.pid).create_time()
    proc.wait()
    assert wait_dead(proc.pid)
    make_repair_slot(make_repair_request(job), command=(proc.pid, started, "x"))

    _harvest(latch)

    (failure,) = failed()
    assert failure["disposition"] == D.JOB_LOST.value


def test_a_slow_job_is_signalled_once_and_never_killed(
    job: RepairJob, latch: AttemptLatch
) -> None:
    long_ago = datetime.now(UTC) - timedelta(hours=2)
    request = make_repair_request(job, started_at=long_ago)
    slot = make_repair_slot(request, worker=os.getpid())

    with _held(slot):
        assert _harvest(latch) == []
        assert _harvest(latch) == []

    (page,) = attention()
    assert page["paused_status"] == "repair_job_slow"
    assert page["orphaned"] is False
    assert page["pid"] == os.getpid()
    assert page["lane"] == _LANE
    assert page["client"] == CLIENT
    assert page["recipe"] == CHANGELOG_SPEC.recipe
    assert page["elapsed_seconds"] >= 2 * 3600 - 5
    assert f"kill -INT {os.getpid()}" in page["breadcrumbs"]
    assert f"tail -f {slot / repair_job.COMMAND_LOG}" in page["breadcrumbs"]
    assert (slot / REQUEST_FILE).exists()
    events = read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
    assert [e.correlation_id for e in events] == [TICKET]


def test_a_young_running_job_is_left_alone(job: RepairJob, latch: AttemptLatch) -> None:
    slot = make_repair_slot(make_repair_request(job))

    with _held(slot):
        assert _harvest(latch) == []

    assert attention() == []
    assert failed() == []


# --- harvest: unreadable state -------------------------------------------------


def test_a_corrupt_request_with_a_free_lock_is_retired(
    job: RepairJob, latch: AttemptLatch, caplog: pytest.LogCaptureFixture
) -> None:
    slot = make_repair_slot(make_repair_request(job))
    (slot / REQUEST_FILE).write_text("{not json", encoding="utf-8")

    assert _harvest(latch) == []

    assert not (slot / REQUEST_FILE).exists()
    assert "repair_job_request_corrupt" in caplog.text


def test_a_corrupt_request_under_a_held_lock_is_left_and_the_rest_harvested(
    job: RepairJob, latch: AttemptLatch, caplog: pytest.LogCaptureFixture
) -> None:
    broken = make_repair_slot(make_repair_request(job), name="a-00000001")
    (broken / REQUEST_FILE).write_text("{not json", encoding="utf-8")
    fine = make_repair_slot(make_repair_request(job), name="b-00000002", result=True)

    with _held(broken):
        _harvest(latch)

    assert (broken / REQUEST_FILE).exists()
    assert not (fine / REQUEST_FILE).exists()
    assert "repair_job_state_unreadable slot=a-00000001" in caplog.text


def test_no_jobs_directory_harvests_nothing(latch: AttemptLatch) -> None:
    assert not repair_job.jobs_root().exists()

    assert _harvest(latch) == []


def test_write_command_records_the_leader_start_time(
    tmp_path: Path, sleeper: subprocess.Popen[bytes]
) -> None:
    write_command(tmp_path, sleeper.pid, "rechain.py")

    record = repair_job.CommandRecord.model_validate_json(
        (tmp_path / repair_job.COMMAND_FILE).read_text(encoding="utf-8")
    )
    assert record.pgid == sleeper.pid
    assert record.started == psutil.Process(sleeper.pid).create_time()
    assert record.argv0 == "rechain.py"


def test_a_zombie_command_leader_reads_as_lost(
    job: RepairJob, latch: AttemptLatch
) -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        leader = psutil.Process(proc.pid)
        started = leader.create_time()
        for _ in range(400):
            if leader.status() == psutil.STATUS_ZOMBIE:
                break
            time.sleep(0.05)
        assert leader.status() == psutil.STATUS_ZOMBIE
        make_repair_slot(make_repair_request(job), command=(proc.pid, started, "x"))

        _harvest(latch)
    finally:
        proc.wait()

    (failure,) = failed()
    assert failure["disposition"] == D.JOB_LOST.value


def test_a_retired_slot_is_skipped_on_later_harvests(
    job: RepairJob, latch: AttemptLatch
) -> None:
    make_repair_slot(make_repair_request(job), result=False)
    _harvest(latch)

    assert _harvest(latch) == []

    assert failed() == []
