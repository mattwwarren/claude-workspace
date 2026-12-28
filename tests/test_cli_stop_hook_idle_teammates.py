"""The Stop hook finishes a session whose only remaining work is idle (#4597).

Every payload and job state starts from the redacted Claude Code 2.1.358
captures (``load_teammate_capture``). A negative case is a fresh parse with one
field changed.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest

from cw import native_daemon
from cw.cli.stop_hook import idle_teammates
from cw.config import load_state, save_state
from cw.dev_queue import load_dev_queue
from cw.events import read_events
from cw.models import (
    HOOK_CONTEXT_RELATIVE_PATH,
    LocalLivenessHandle,
    OrchestratorEventType,
    QueueItemStatus,
    Session,
    SessionStatus,
    Stage,
)
from tests._clients_yaml import staged_client, write_clients_yaml
from tests._shared.claude_home_files import (
    load_teammate_capture,
    nested_subagent_job_state,
    write_job_state,
)
from tests._shared.session_seeding import _make_daemon_session, _seed_sessions
from tests._shared.stop_hook_context import (
    _invoke_hook_command,
    _read_context,
    _read_stamp,
    _seed_running_row,
    _stage_emitted_result,
    _stop_payload,
    _write_hook_context_file,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from click.testing import Result

    from cw.native_daemon import FakeNativeDaemonClient
    from tests._shared.gate_job_fixtures import GateJobs

_SHORT = "abcdef12"
_CSID = f"{_SHORT}-3456-4789-8abc-def012345678"
_SESSION_ID = "sess4597"
_TICKET = "4597"
_LOGGER = "cw.cli.stop_hook"
_MARKER = "PROVIDER-ENV-MARKER-4597"
_MIN_DELAY_SECONDS = 2.0
_SLEEP = "cw.cli.stop_hook.idle_teammates.time.sleep"


class _World(NamedTuple):
    """One seeded session and the seams a Stop crosses."""

    session: Session
    worktree: Path
    jobs: Path
    daemon: FakeNativeDaemonClient
    sleeps: list[float]

    def write_job(self, state: dict[str, Any]) -> Path:
        return write_job_state(
            self.jobs, _SHORT, {**state, "providerEnv": {"TOKEN": _MARKER}}
        )

    def stop(self, background_tasks: object, **extra: object) -> Result:
        captured = load_teammate_capture()["both_idle"]["stop"]
        payload = {
            **captured,
            **_stop_payload(self.worktree, session_id=_CSID),
            "background_tasks": background_tasks,
            **extra,
        }
        result: Result = _invoke_hook_command("signal-stop", payload)
        assert result.exit_code == 0, result.output
        return result

    def current(self) -> Session:
        return next(s for s in load_state().sessions if s.id == _SESSION_ID)

    def assert_left_running(self) -> None:
        assert self.current().status is SessionStatus.ACTIVE
        assert self.daemon.stop_calls == []
        assert _events(OrchestratorEventType.SESSION_COMPLETED) == []


def _events(event_type: OrchestratorEventType) -> list[Any]:
    return [e for e in read_events() if e.type == event_type]


def _seed_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    daemon: FakeNativeDaemonClient,
    *,
    headless: bool = True,
    staged: bool = True,
    stage: Stage = Stage.IMPL,
    worktree: Path | None = None,
    **session_overrides: object,
) -> _World:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if worktree is None:
        worktree = tmp_path / "worktree"
        worktree.mkdir()
    values: dict[str, object] = {
        "id": _SESSION_ID,
        "name": f"client-a/auto-dev/{_TICKET}",
        "workspace_path": workspace,
        "worktree_path": worktree,
        "surface_ref": _SHORT,
        **session_overrides,
    }
    session = _make_daemon_session(**values)
    _seed_sessions(session)
    _write_hook_context_file(
        worktree,
        workspace_path=workspace,
        headless=headless,
        session_id=_SESSION_ID,
        ticket_id=_TICKET,
    )
    write_clients_yaml(
        staged_client("client-a", workspace, sentinel_mismatch_veto=True)
    )
    _seed_running_row(worktree, stage=stage)
    if staged:
        _stage_emitted_result(session, worktree)
    jobs = tmp_path / "jobs"
    monkeypatch.setattr(native_daemon, "_JOBS_PATH", jobs)
    monkeypatch.setattr(
        "cw.cli.stop_hook.command.get_native_daemon_client", lambda: daemon
    )
    sleeps: list[float] = []
    monkeypatch.setattr(_SLEEP, sleeps.append)
    return _World(session, worktree, jobs, daemon, sleeps)


@pytest.fixture
def world(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mock_native_daemon: FakeNativeDaemonClient,
) -> _World:
    return _seed_world(tmp_path, monkeypatch, mock_native_daemon)


def _idle_tasks() -> list[Any]:
    tasks: list[Any] = load_teammate_capture()["both_idle"]["stop"]["background_tasks"]
    return tasks


def _idle_state() -> dict[str, Any]:
    state: dict[str, Any] = load_teammate_capture()["both_idle"]["job_state"]
    return state


def _nested(moment: str) -> list[Any]:
    block = load_teammate_capture()["idle_teammate_with_running_subagent"][moment]
    tasks: list[Any] = block["background_tasks"]
    return tasks


def _rule_records(caplog: pytest.LogCaptureFixture, verb: str) -> list[str]:
    prefix = f"idle_teammate_rule {verb}: "
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)]


class TestCompletes:
    def test_staged_result_with_only_idle_teammates_finishes_the_session(
        self, world: _World, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger=_LOGGER)
        world.write_job(_idle_state())

        world.stop(_idle_tasks())

        assert world.current().status is SessionStatus.COMPLETED
        assert world.daemon.stop_calls == [_SHORT]
        [event] = _events(OrchestratorEventType.SESSION_COMPLETED)
        assert event.payload["ticket_id"] == _TICKET
        [row] = load_dev_queue().tasks
        assert row.status is QueueItemStatus.PENDING
        assert row.stage is Stage.REVIEW
        assert row.session_id is None
        assert _read_stamp(world.worktree)["unresolved_count"] == 0
        [delay] = world.sleeps
        assert delay >= _MIN_DELAY_SECONDS
        assert _rule_records(caplog, "fired") == [
            f"idle_teammate_rule fired: session={_SESSION_ID} surface_ref={_SHORT} "
            f"ticket={_TICKET} teammates=2 agents=2 result=staged"
        ]

    def test_a_finished_nested_subagent_does_not_hold_the_session(
        self, world: _World
    ) -> None:
        moment = "last_lead_stop_after_finish"
        world.write_job(nested_subagent_job_state(moment))

        world.stop(_nested(moment))

        assert world.current().status is SessionStatus.COMPLETED
        assert world.daemon.stop_calls == [_SHORT]

    def test_partial_route_then_idle_completes_without_a_second_route(
        self,
        world: _World,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger=_LOGGER)
        working = load_teammate_capture()["slow_still_working"]
        world.write_job(working["job_state"])
        world.stop(working["stop"]["background_tasks"])
        world.assert_left_running()
        [row] = load_dev_queue().tasks
        assert row.stage is Stage.REVIEW
        assert _read_stamp(world.worktree)["unresolved_count"] == 2

        def _no_second_route(*_a: object, **_k: object) -> None:
            message = "the result was already routed"
            raise AssertionError(message)

        monkeypatch.setattr(
            "cw.cli.stop_hook.headless._apply_sentinel_to_task", _no_second_route
        )
        world.write_job(_idle_state())
        caplog.clear()
        world.stop(_idle_tasks())

        assert world.current().status is SessionStatus.COMPLETED
        assert world.daemon.stop_calls == [_SHORT]
        assert load_dev_queue().tasks == [row]
        [fired] = _rule_records(caplog, "fired")
        assert fired.endswith("result=routed")
        assert (
            "agent_spawn_stamp cleared: unresolved_count 2 -> 0 "
            "(no blocking background work)"
        ) in caplog.messages


class TestStaysActiveOnThePayload:
    """A non-teammate entry vetoes, even with a job state that reads idle."""

    def _with_extra(self, extra: object) -> list[Any]:
        return [*_idle_tasks(), extra]

    @pytest.mark.parametrize(
        "extra",
        [
            pytest.param({"id": "id4", "type": "shell"}, id="shell"),
            pytest.param({"id": "id4", "type": "subagent"}, id="subagent"),
            pytest.param({"id": "id4", "type": "something_new"}, id="unknown-type"),
            pytest.param({"id": "id4"}, id="no-type"),
            pytest.param("id4", id="non-dict"),
        ],
    )
    def test_any_other_entry_vetoes(self, world: _World, extra: object) -> None:
        world.write_job(_idle_state())

        world.stop(self._with_extra(extra))

        world.assert_left_running()
        assert world.sleeps == []

    @pytest.mark.parametrize("bad_id", [None, "", 7, ["id3"]])
    def test_a_teammate_without_a_usable_id_vetoes(
        self, world: _World, bad_id: object
    ) -> None:
        world.write_job(_idle_state())
        tasks = _idle_tasks()
        tasks[0]["id"] = bad_id

        world.stop(tasks)

        world.assert_left_running()

    @pytest.mark.parametrize(
        "scenario", ["slow_still_working", "idle_teammate_with_running_shell"]
    )
    def test_captured_busy_scenarios(self, world: _World, scenario: str) -> None:
        captured = load_teammate_capture()[scenario]
        world.write_job(captured["job_state"])

        world.stop(captured["stop"]["background_tasks"])

        world.assert_left_running()

    def test_captured_running_nested_subagent(self, world: _World) -> None:
        moment = "lead_stop_subagent_running"
        world.write_job(nested_subagent_job_state(moment))

        world.stop(_nested(moment))

        world.assert_left_running()


class TestStaysActiveOnTheSession:
    def test_no_result(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mock_native_daemon: FakeNativeDaemonClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger=_LOGGER)
        world = _seed_world(tmp_path, monkeypatch, mock_native_daemon, staged=False)

        world.stop(_idle_tasks())

        world.assert_left_running()
        assert "idle_teammate_rule" not in caplog.text

    def test_non_headless(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """An already-routed marker does not stand in for a headless context."""
        world = _seed_world(tmp_path, monkeypatch, mock_native_daemon, headless=False)
        state = load_state()
        state.sessions[0].last_result = {
            **(state.sessions[0].last_result or {}),
            "sentinel_partial_route_consumed": True,
        }
        save_state(state)
        world.write_job(_idle_state())

        world.stop(_idle_tasks())

        world.assert_left_running()

    def test_foreign_hook(self, world: _World) -> None:
        world.write_job(_idle_state())

        world.stop(_idle_tasks(), session_id="99999999-another-claude")

        world.assert_left_running()
        assert world.sleeps == []

    @pytest.mark.parametrize("surface_ref", [None, "../escape", "ABCDEF12"])
    def test_no_native_surface_ref(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mock_native_daemon: FakeNativeDaemonClient,
        surface_ref: str | None,
    ) -> None:
        world = _seed_world(
            tmp_path, monkeypatch, mock_native_daemon, surface_ref=surface_ref
        )
        world.write_job(_idle_state())
        monkeypatch.setattr(
            idle_teammates,
            "read_supervisor_fan",
            lambda _ref: pytest.fail("job state read for a non-native surface"),
        )

        world.stop(_idle_tasks(), session_id=surface_ref or _CSID)

        world.assert_left_running()

    def test_local_executor_session(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        world = _seed_world(
            tmp_path,
            monkeypatch,
            mock_native_daemon,
            local_liveness=LocalLivenessHandle(pid=4242, start_time_ns=1),
        )
        world.write_job(_idle_state())

        world.stop(_idle_tasks())

        world.assert_left_running()

    def test_an_unknown_session_has_no_snapshot(self) -> None:
        assert (
            idle_teammates.idle_teammates_only(
                {"background_tasks": _idle_tasks()},
                {"headless": True, "staged_emit_result": True},
                None,
            )
            is False
        )

    @pytest.mark.parametrize("raw", [None, [], {"id": "id3"}])
    def test_no_entries_never_reads_job_state(
        self, world: _World, monkeypatch: pytest.MonkeyPatch, raw: object
    ) -> None:
        monkeypatch.setattr(
            idle_teammates,
            "read_supervisor_fan",
            lambda _ref: pytest.fail("job state read with no teammate entry"),
        )

        assert (
            idle_teammates.idle_teammates_only(
                {"background_tasks": raw, "session_id": _CSID},
                _read_context(world.worktree),
                world.current(),
            )
            is False
        )


class TestStaysActiveOnTheJobState:
    def test_an_unlisted_agent_still_working_vetoes(
        self, world: _World, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger=_LOGGER)
        moment = "lead_stop_subagent_running"
        state = nested_subagent_job_state(moment)
        state["fan"] = [e for e in state["fan"] if e["kind"] != "shell"]
        world.write_job(state)

        world.stop([t for t in _nested(moment) if t["type"] == "teammate"])

        world.assert_left_running()
        assert world.sleeps == []
        assert _rule_records(caplog, "waiting") == [
            f"idle_teammate_rule waiting: session={_SESSION_ID} "
            f"surface_ref={_SHORT} read=1 reason=agent_busy"
        ]

    def test_an_unlisted_open_shell_vetoes(
        self, world: _World, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger=_LOGGER)
        captured = load_teammate_capture()["idle_teammate_with_running_shell"]
        world.write_job(captured["job_state"])
        tasks = captured["stop"]["background_tasks"]

        world.stop([t for t in tasks if t["type"] == "teammate"])

        world.assert_left_running()
        [waiting] = _rule_records(caplog, "waiting")
        assert waiting.endswith("read=1 reason=shell_busy")

    @pytest.mark.parametrize(
        ("corrupt", "reason"),
        [
            pytest.param(lambda p: p.unlink(), "unavailable", id="missing"),
            pytest.param(lambda p: p.write_text("{"), "unavailable", id="bad-json"),
            pytest.param(
                lambda p: p.write_text(json.dumps({**_idle_state(), "fan": {}})),
                "unavailable",
                id="fan-not-a-list",
            ),
            pytest.param(
                lambda p: p.write_text(
                    json.dumps({**_idle_state(), "fan": [_idle_state()["fan"][0]] * 2})
                ),
                "unavailable",
                id="duplicate-id",
            ),
            pytest.param(
                lambda p: p.write_text(
                    json.dumps({**_idle_state(), "fan": _idle_state()["fan"][:1]})
                ),
                "entry_missing",
                id="id-absent",
            ),
        ],
    )
    def test_an_unexpected_job_state_vetoes_and_warns(
        self,
        world: _World,
        caplog: pytest.LogCaptureFixture,
        corrupt: Callable[[Path], object],
        reason: str,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger=_LOGGER)
        corrupt(world.write_job(_idle_state()))

        world.stop(_idle_tasks())

        world.assert_left_running()
        assert _rule_records(caplog, "job_state_unexpected") == [
            f"idle_teammate_rule job_state_unexpected: session={_SESSION_ID} "
            f"surface_ref={_SHORT} teammates=2 read=1 reason={reason}"
        ]
        [record] = [r for r in caplog.records if "job_state_unexpected" in r.message]
        assert record.levelno == logging.WARNING

    def test_a_mixed_payload_still_warns_on_a_missing_job_state(
        self, world: _World, caplog: pytest.LogCaptureFixture
    ) -> None:
        world.stop([*_idle_tasks(), {"id": "id9", "type": "shell"}])

        world.assert_left_running()
        [warning] = _rule_records(caplog, "job_state_unexpected")
        assert "teammates=2 read=1 reason=unavailable" in warning


class TestSecondRead:
    @pytest.mark.parametrize("change", ["agent_wakes", "shell_starts"])
    def test_work_that_starts_during_the_delay_vetoes(
        self,
        world: _World,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        change: str,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger=_LOGGER)
        world.write_job(_idle_state())

        def _wake(_seconds: float) -> None:
            state = _idle_state()
            if change == "agent_wakes":
                del state["fan"][1]["doneAt"]
            else:
                captured = load_teammate_capture()["idle_teammate_with_running_shell"]
                state["fan"].append(captured["job_state"]["fan"][1])
            world.write_job(state)

        monkeypatch.setattr(_SLEEP, _wake)

        world.stop(_idle_tasks())

        world.assert_left_running()
        [waiting] = _rule_records(caplog, "waiting")
        reason = "agent_busy" if change == "agent_wakes" else "shell_busy"
        assert waiting.endswith(f"read=2 reason={reason}")
        assert _rule_records(caplog, "fired") == []


class TestOtherHolds:
    def test_a_live_gate_job_still_blocks_a_routed_session(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mock_native_daemon: FakeNativeDaemonClient,
        gate_jobs: GateJobs,
        make_git_repo: Callable[..., Path],
    ) -> None:
        world = _seed_world(
            tmp_path,
            monkeypatch,
            mock_native_daemon,
            worktree=make_git_repo("worktree"),
        )
        working = load_teammate_capture()["slow_still_working"]
        world.write_job(working["job_state"])
        world.stop(working["stop"]["background_tasks"])
        gate_jobs.start(world.worktree, "tests", gate_jobs.command("idle"))
        world.write_job(_idle_state())

        result = world.stop(_idle_tasks())

        assert '"decision": "block"' in result.output
        world.assert_left_running()

    def test_a_refused_route_completes_nothing(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        world = _seed_world(
            tmp_path, monkeypatch, mock_native_daemon, stage=Stage.REVIEW
        )
        world.write_job(_idle_state())

        world.stop(_idle_tasks())

        world.assert_left_running()
        assert len(_events(OrchestratorEventType.SENTINEL_STAGE_MISMATCH)) == 1


def test_a_routed_session_with_no_new_result_reaches_the_continuation_check(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mock_native_daemon: FakeNativeDaemonClient,
) -> None:
    """Idle teammates do not suppress the #2348 check, as an empty list does not."""
    world = _seed_world(tmp_path, monkeypatch, mock_native_daemon, staged=False)
    state = load_state()
    state.sessions[0].last_result = {"sentinel_partial_route_consumed": True}
    save_state(state)
    world.write_job(_idle_state())
    continued: list[str] = []
    monkeypatch.setattr(
        "cw.cli.stop_hook.command.maybe_continue_headless_turn",
        lambda session, *_a: continued.append(session.id),
    )

    world.stop(_idle_tasks())

    assert continued == [_SESSION_ID]


def test_no_provider_env_value_leaves_the_job_state(
    world: _World, tmp_config_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    world.write_job(load_teammate_capture()["slow_still_working"]["job_state"])
    world.stop(_idle_tasks())
    world.write_job(_idle_state())
    world.stop(_idle_tasks())

    assert world.current().status is SessionStatus.COMPLETED
    assert _MARKER not in caplog.text
    assert _MARKER not in json.dumps([e.model_dump(mode="json") for e in read_events()])
    assert _MARKER not in (world.worktree / HOOK_CONTEXT_RELATIVE_PATH).read_text()
    assert _MARKER not in load_state().model_dump_json()
