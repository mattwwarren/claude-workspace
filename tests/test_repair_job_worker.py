"""Tests for the detached repair job's entry point (#4269).

The job runs in-process here (``run_repair_job``) against the conflict-repair
fakes: ``ScriptedGit`` for git, ``FakeGhHead`` for gh, the mechanical tests'
``ScriptedCommands`` for the declared commands. The config, clients and queue
it re-loads are the test-isolated files. One case at the end spawns the real
job process.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from cw.declared_command import CommandOutcome
from cw.dev_queue import load_dev_queue, save_dev_queue
from cw.models import DevQueueStore, LaneConfig, QueueItemStatus
from cw.reconcile.review_recipes import repair_job
from cw.reconcile.review_recipes import repair_job_worker as worker
from cw.reconcile.review_recipes._shared import RECIPE_REPAIR_MECHANICAL_CONFLICT
from cw.reconcile.review_recipes.mechanical_repair import _LATCH, MECHANICAL_SPEC
from cw.reconcile.review_recipes.repair_job import (
    PUSH_FILE,
    REQUEST_FILE,
    RESULT_FILE,
    JobResult,
    harvest_repair_jobs,
    launch_repair_job,
    slot_dir,
    slot_key,
)
from cw.reconcile.review_recipes.repair_job_worker import (
    RepairCancelledError,
    run_repair_job,
)
from cw.repair_disposition import RepairDisposition as D
from tests._changelog_cut_helpers import BRANCH, TICKET
from tests._changelog_repair_helpers import (
    EXPECTED_SHA,
    NEW_SHA,
    PR_URL,
    FakeArmScript,
    GitResult,
    ScriptedGit,
    attention,
    failed,
    make_client,
    make_repair_job,
    make_repair_request,
    make_repair_slot,
    origin_file,
    repair_task,
    taken,
)
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._doctor_helpers import write_orchestrator_yaml
from tests._session_home import write_minimal_gitconfig
from tests._shared.process_liveness import wait_dead
from tests.test_mechanical_repair import (
    ENTRY,
    REPAIR_ARGV,
    VERIFY_ARGV,
    ScriptedCommands,
    merge_happy_rules,
)
from tests.test_mechanical_repair_real_git import (
    _install_commands,
    build_declared_conflict_repo,
)

if TYPE_CHECKING:
    from cw.reconcile.review_recipes.repair_job import RepairJobRequest
    from tests._changelog_repair_helpers import FakeGhHead, LogEntry

pytestmark = pytest.mark.usefixtures("repair_events")

_KEY = ("acme", TICKET, PR_URL)
_ENABLED = "review_recipes_enabled: true\n"


def _write_clients(
    workspace: Path, *, lane_value: bool = True, entry: bool = True
) -> None:
    lane = LaneConfig(
        name="default", review_recipes={RECIPE_REPAIR_MECHANICAL_CONFLICT: lane_value}
    )
    write_clients_yaml(
        ClientSpec(
            "acme",
            workspace,
            default_branch="main",
            worktree_base=workspace.parent / "wt",
            lanes=[lane],
            extra={"mechanical_conflict_repair": ENTRY} if entry else {},
        )
    )


def _edit_row(**fields: Any) -> None:
    store = load_dev_queue()
    for name, value in fields.items():
        setattr(store.tasks[0], name, value)
    save_dev_queue(store)


@pytest.fixture
def git(monkeypatch: pytest.MonkeyPatch, log: list[LogEntry]) -> ScriptedGit:
    return ScriptedGit(log, merge_happy_rules()).install(monkeypatch)


@pytest.fixture
def cmds(monkeypatch: pytest.MonkeyPatch, log: list[LogEntry]) -> ScriptedCommands:
    return ScriptedCommands(log).install(monkeypatch)


@pytest.fixture
def request_(repair_workspace: Path) -> RepairJobRequest:
    """The queued row, its config on disk, and the launcher's request."""
    _write_clients(repair_workspace)
    write_orchestrator_yaml(_ENABLED)
    save_dev_queue(DevQueueStore(tasks=[repair_task()]))
    client = make_client(repair_workspace, mechanical_conflict_repair=ENTRY)
    return make_repair_request(make_repair_job(client, spec=MECHANICAL_SPEC))


@pytest.fixture
def slot(request_: RepairJobRequest) -> Path:
    return make_repair_slot(request_)


def _result(slot: Path) -> bool:
    text = (slot / RESULT_FILE).read_text(encoding="utf-8")
    return JobResult.model_validate_json(text).saturate


def _pushed(git: ScriptedGit) -> bool:
    return any(argv[0] == "push" for argv in git.stripped())


def _during_verify(cmds: ScriptedCommands, change: Any) -> None:
    """Run *change* while the verify command runs, then let it pass."""

    def _verify(_call: Any) -> CommandOutcome:
        change()
        return CommandOutcome(0, "ok")

    cmds.set(VERIFY_ARGV[0], _verify)


# --- stale ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda: save_dev_queue(DevQueueStore(tasks=[])), id="row-gone"),
        pytest.param(
            lambda: _edit_row(status=QueueItemStatus.PENDING), id="not-repair-shape"
        ),
        pytest.param(lambda: _edit_row(pr_url=f"{PR_URL}0"), id="pr-url"),
        pytest.param(lambda: _edit_row(base_branch="release"), id="base"),
        pytest.param(
            lambda: write_orchestrator_yaml("review_recipes_enabled: false\n"),
            id="disabled",
        ),
    ],
)
@pytest.mark.usefixtures("head", "arm", "cmds")
def test_a_stale_job_writes_no_event_and_does_not_saturate(
    slot: Path, git: ScriptedGit, change: Any
) -> None:
    change()

    run_repair_job(slot)

    assert _result(slot) is False
    assert failed() == []
    assert taken() == []
    assert git.calls == []


def test_a_client_gone_before_the_job_starts_is_stale(
    slot: Path, tmp_path: Path
) -> None:
    write_clients_yaml(ClientSpec("other", tmp_path))

    run_repair_job(slot)

    assert _result(slot) is False
    assert failed() == []


# --- outcomes ------------------------------------------------------------------


@pytest.mark.usefixtures("head", "cmds")
def test_success_saturates_and_writes_push_json(
    slot: Path, git: ScriptedGit, arm: FakeArmScript
) -> None:
    run_repair_job(slot)

    assert _result(slot) is True
    assert len(taken()) == 1
    assert _pushed(git)
    push = (slot / PUSH_FILE).read_text(encoding="utf-8")
    assert EXPECTED_SHA in push
    assert NEW_SHA in push
    assert len(arm.calls()) == 1


@pytest.mark.usefixtures("head", "arm", "git")
def test_a_deterministic_park_saturates(slot: Path, cmds: ScriptedCommands) -> None:
    cmds.set(REPAIR_ARGV[0], CommandOutcome(1, "boom"))

    run_repair_job(slot)

    assert _result(slot) is True
    (failure,) = failed()
    assert failure["disposition"] == D.REPAIR_FAILED.value


@pytest.mark.usefixtures("head", "arm", "cmds")
def test_a_transient_park_does_not_saturate(slot: Path, git: ScriptedGit) -> None:
    git.set(("push",), GitResult(1, "", "stale info"))

    run_repair_job(slot)

    assert _result(slot) is False
    (failure,) = failed()
    assert failure["disposition"] == D.PUSH_REJECTED.value


@pytest.mark.usefixtures("head", "arm", "cmds", "git")
def test_a_crash_becomes_pr_action_failed(
    slot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> str | None:
        msg = "boom"
        raise RuntimeError(msg)

    monkeypatch.setattr(worker, "dispatch_repair", _boom)

    run_repair_job(slot)

    (failure,) = failed()
    assert failure["error"] == "RuntimeError: boom"
    assert _result(slot) is False


@pytest.mark.usefixtures("head", "git", "arm")
def test_the_command_watch_records_the_group_and_the_live_log(
    slot: Path, cmds: ScriptedCommands, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[tuple[Path, int, str]] = []
    monkeypatch.setattr(worker, "write_command", lambda *args: recorded.append(args))

    run_repair_job(slot)

    watches = [call.watch for call in cmds.calls]
    assert [w.output_path for w in watches] == [slot / "command.log"] * 2
    on_start = watches[0].on_start
    assert on_start is not None
    on_start(123, "rechain.sh")
    assert recorded == [(slot, 123, "rechain.sh")]


# --- before_push ---------------------------------------------------------------


@pytest.mark.usefixtures("head")
def test_a_row_that_changed_before_the_push_stops_with_row_changed(
    slot: Path, git: ScriptedGit, cmds: ScriptedCommands, arm: FakeArmScript
) -> None:
    _during_verify(cmds, lambda: _edit_row(status=QueueItemStatus.PENDING))

    run_repair_job(slot)

    (failure,) = failed()
    assert failure["disposition"] == D.ROW_CHANGED.value
    assert "nothing was disarmed or pushed" in failure["error"]
    assert _result(slot) is False
    assert not _pushed(git)
    assert arm.calls() == []
    assert not (slot / PUSH_FILE).exists()


@pytest.mark.parametrize(
    "disable",
    [
        pytest.param(
            lambda _ws: write_orchestrator_yaml("review_recipes_enabled: false\n"),
            id="master-switch",
        ),
        pytest.param(lambda ws: _write_clients(ws, lane_value=False), id="lane"),
        pytest.param(
            lambda _ws: _edit_row(
                review_recipes={RECIPE_REPAIR_MECHANICAL_CONFLICT: False}
            ),
            id="ticket",
        ),
        pytest.param(lambda ws: _write_clients(ws, entry=False), id="entry-removed"),
    ],
)
@pytest.mark.usefixtures("head")
def test_a_disable_mid_job_stops_before_the_push(
    slot: Path,
    git: ScriptedGit,
    cmds: ScriptedCommands,
    arm: FakeArmScript,
    head: FakeGhHead,
    repair_workspace: Path,
    disable: Any,
) -> None:
    _during_verify(cmds, lambda: disable(repair_workspace))

    run_repair_job(slot)

    (failure,) = failed()
    assert failure["disposition"] == D.RECIPE_DISABLED.value
    assert _result(slot) is False
    assert not _pushed(git)
    assert head.disarm_calls == 0
    assert arm.calls() == []
    assert not (slot / PUSH_FILE).exists()


@pytest.mark.parametrize(
    "breaks",
    [
        pytest.param(
            lambda _mp: write_orchestrator_yaml("review_recipes_enabled: [\n"),
            id="yaml-error",
        ),
        pytest.param(
            lambda _mp: write_orchestrator_yaml("review_recipes_enabled: {a: 1}\n"),
            id="cw-error",
        ),
        pytest.param(
            lambda mp: mp.setattr(worker, "build_fence_snapshot", _oserror),
            id="oserror",
        ),
    ],
)
@pytest.mark.usefixtures("head")
def test_a_reload_failure_before_the_push_is_transient_row_changed(
    slot: Path,
    git: ScriptedGit,
    cmds: ScriptedCommands,
    arm: FakeArmScript,
    monkeypatch: pytest.MonkeyPatch,
    breaks: Any,
) -> None:
    _during_verify(cmds, lambda: breaks(monkeypatch))

    run_repair_job(slot)

    (failure,) = failed()
    assert failure["disposition"] == D.ROW_CHANGED.value
    assert "could not reload" in failure["error"]
    assert _result(slot) is False
    assert not _LATCH.blocked(_KEY)
    assert not _pushed(git)
    assert arm.calls() == []
    assert not (slot / PUSH_FILE).exists()


def _oserror(*_args: Any, **_kwargs: Any) -> Any:
    msg = "ledger unreadable"
    raise OSError(msg)


@pytest.mark.usefixtures("head", "arm", "cmds")
def test_a_reload_failure_at_job_start_is_harvested_as_lost(
    slot: Path, git: ScriptedGit
) -> None:
    write_orchestrator_yaml("review_recipes_enabled: [\n")

    with pytest.raises(yaml.YAMLError):
        run_repair_job(slot)

    assert not (slot / RESULT_FILE).exists()
    assert git.calls == []
    harvest_repair_jobs({MECHANICAL_SPEC.recipe: _LATCH})
    (failure,) = failed()
    assert failure["disposition"] == D.JOB_LOST.value
    assert "nothing was disarmed or pushed" in failure["error"]
    assert not _LATCH.blocked(_KEY)
    assert not (slot / REQUEST_FILE).exists()


@pytest.mark.usefixtures("head", "arm", "git")
def test_the_fresh_fence_snapshot_decides_the_arm(
    slot: Path, cmds: ScriptedCommands, repair_workspace: Path
) -> None:
    def _clean_mode() -> None:
        write_clients_yaml(
            ClientSpec(
                "acme",
                repair_workspace,
                default_branch="main",
                worktree_base=repair_workspace.parent / "wt",
                lanes=[
                    LaneConfig(
                        name="default",
                        review_recipes={RECIPE_REPAIR_MECHANICAL_CONFLICT: True},
                    )
                ],
                extra={
                    "mechanical_conflict_repair": ENTRY,
                    "review": {"convergence": "clean"},
                },
            )
        )

    _during_verify(cmds, _clean_mode)

    run_repair_job(slot)

    (page,) = attention()
    assert page["paused_status"] == "mechanical_repair_unarmed"
    assert _result(slot) is True


# --- cancel and interrupt -------------------------------------------------------


@pytest.mark.parametrize(
    ("signum", "disposition", "saturate", "cause"),
    [
        (signal.SIGINT, D.JOB_CANCELLED, True, "cancelled by SIGINT"),
        (signal.SIGTERM, D.JOB_LOST, False, "interrupted by SIGTERM"),
        (signal.SIGHUP, D.JOB_LOST, False, "interrupted by SIGHUP"),
    ],
)
@pytest.mark.usefixtures("head", "arm")
def test_a_signal_before_the_push_step(
    slot: Path,
    git: ScriptedGit,
    cmds: ScriptedCommands,
    signum: int,
    disposition: D,
    saturate: bool,
    cause: str,
) -> None:
    cmds.set(VERIFY_ARGV[0], RepairCancelledError(signum))

    run_repair_job(slot)

    (failure,) = failed()
    assert failure["disposition"] == disposition.value
    assert failure["error"].startswith(f"repair job {cause};")
    assert "nothing was disarmed or pushed" in failure["error"]
    assert _result(slot) is saturate
    assert not _pushed(git)


@pytest.mark.usefixtures("head", "arm", "cmds")
def test_a_signal_after_push_json_is_push_outcome_unknown(
    slot: Path, git: ScriptedGit
) -> None:
    def _interrupted(_argv: tuple[str, ...]) -> GitResult:
        raise RepairCancelledError(signal.SIGTERM)

    git.set(("push",), _interrupted)

    run_repair_job(slot)

    (failure,) = failed()
    assert failure["disposition"] == D.PUSH_OUTCOME_UNKNOWN.value
    assert failure["evidence_snapshot"]["expected_sha"] == EXPECTED_SHA
    assert failure["evidence_snapshot"]["new_sha"] == NEW_SHA
    assert "the push may have landed" in failure["error"]
    assert _result(slot) is True


@pytest.mark.usefixtures("head", "arm", "git")
def test_a_failed_cancel_event_leaves_no_result(
    slot: Path, cmds: ScriptedCommands, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_inbox(*_args: Any, **_kwargs: Any) -> None:
        msg = "disk full"
        raise OSError(msg)

    cmds.set(VERIFY_ARGV[0], RepairCancelledError(signal.SIGINT))
    monkeypatch.setattr(worker, "emit_job_failure", _no_inbox)

    with pytest.raises(OSError, match="disk full"):
        run_repair_job(slot)

    assert not (slot / RESULT_FILE).exists()


def _recorder(installed: dict[int, object]) -> Any:
    def _install(signum: int, handler: object) -> None:
        installed[signum] = handler

    return _install


def test_the_signal_handler_raises_once_then_ignores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed: dict[int, object] = {}
    monkeypatch.setattr(
        worker.signal,
        "signal",
        lambda signum, handler: installed.update({signum: handler}),
    )

    with pytest.raises(RepairCancelledError) as caught:
        worker._on_signal(signal.SIGTERM, None)

    assert caught.value.signum == signal.SIGTERM
    assert isinstance(caught.value, KeyboardInterrupt)
    assert installed == dict.fromkeys(worker._HANDLED_SIGNALS, signal.SIG_IGN)


def test_main_holds_the_lock_and_installs_the_handlers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed: dict[int, object] = {}
    ran: list[tuple[Path, bool]] = []
    monkeypatch.setattr(
        worker.signal,
        "signal",
        lambda signum, handler: installed.update({signum: handler}),
    )
    lock = tmp_path / "lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT)
    os.set_inheritable(fd, True)

    def _run(slot: Path) -> None:
        ran.append((slot, os.get_inheritable(fd)))

    monkeypatch.setattr(worker, "run_repair_job", _run)

    worker.main([str(tmp_path), str(fd)])

    assert ran == [(tmp_path, False)]
    assert installed == dict.fromkeys(worker._HANDLED_SIGNALS, worker._on_signal)
    with pytest.raises(OSError, match="Bad file descriptor"):  # closed with the job
        os.fstat(fd)


# --- the real job process --------------------------------------------------------

_SITECUSTOMIZE = """\
import cw.gh
from cw.gh import PrHead


def _head(pr_url, *args, **kwargs):
    return PrHead({branch!r}, {oid!r}, "main", "OPEN", False)


cw.gh.fetch_pr_head = _head
"""

_HUNG_VERIFY = """\
#!{python}
import os
import pathlib
import time

pathlib.Path({pid_file!r}).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(60)
"""


@pytest.fixture
def real_job_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the child's HOME and XDG dirs at this test's config and state.

    Restated rather than shared with ``test_confirmation_jobs``'s
    ``detached_children``, which carries a confirm-specific child hook.
    """
    write_minimal_gitconfig(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / ".local" / "share"))
    hooks = tmp_path / "child-site"
    hooks.mkdir()
    monkeypatch.setenv("PYTHONPATH", str(hooks))
    return hooks


def _wait_for(predicate: Any, *, within: float = 30.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


@pytest.mark.real_repair_worker
@pytest.mark.platform_sensitive
@pytest.mark.parametrize(
    ("signum", "disposition", "saturate"),
    [
        (signal.SIGINT, D.JOB_CANCELLED, True),
        (signal.SIGTERM, D.JOB_LOST, False),
    ],
)
def test_a_signalled_real_job_kills_its_command_and_removes_the_scratch(
    make_git_repo: Any,
    real_job_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    signum: int,
    disposition: D,
    saturate: bool,
) -> None:
    monkeypatch.setattr(repair_job, "_CHILDREN", [])
    scenario = build_declared_conflict_repo(make_git_repo)
    (real_job_env / "sitecustomize.py").write_text(
        _SITECUSTOMIZE.format(branch=BRANCH, oid=scenario.branch_sha),
        encoding="utf-8",
    )
    entry = _install_commands(scenario.clone)
    pid_file = tmp_path / "verify.pid"
    verify = scenario.clone / "scripts" / "single_head.py"
    verify.write_text(
        _HUNG_VERIFY.format(python=sys.executable, pid_file=str(pid_file)),
        encoding="utf-8",
    )
    FakeArmScript(scenario.clone)
    _write_clients(scenario.clone)
    write_clients_yaml(
        ClientSpec(
            "acme",
            scenario.clone,
            default_branch="main",
            worktree_base=scenario.clone.parent / "wt",
            lanes=[
                LaneConfig(
                    name="default",
                    review_recipes={RECIPE_REPAIR_MECHANICAL_CONFLICT: True},
                )
            ],
            extra={"mechanical_conflict_repair": entry},
        )
    )
    write_orchestrator_yaml(_ENABLED)
    save_dev_queue(DevQueueStore(tasks=[repair_task()]))
    client = make_client(scenario.clone, mechanical_conflict_repair=entry)
    job = make_repair_job(client, spec=MECHANICAL_SPEC)
    slot = slot_dir(slot_key(client))
    command_pid: int | None = None
    try:
        assert launch_repair_job(job) == TICKET
        (child,) = repair_job._CHILDREN
        assert _wait_for(pid_file.exists), (slot / "job.log").read_text("utf-8")
        command_pid = int(pid_file.read_text(encoding="utf-8"))

        os.kill(child.pid, signum)
        assert child.wait(timeout=60) == 0, (slot / "job.log").read_text("utf-8")
        assert wait_dead(command_pid)
    finally:
        if command_pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(command_pid, signal.SIGKILL)

    assert _result(slot) is saturate
    (failure,) = failed()
    assert failure["disposition"] == disposition.value
    assert not (scenario.clone.parent / "wt" / f".mechanical-repair-{TICKET}").exists()
    assert origin_file(scenario, "migrations/head.txt") == "0002_branch\n"
