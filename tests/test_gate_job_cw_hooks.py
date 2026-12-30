"""The cw side of gate jobs (#4267): ``cw.gate_job_marker``, the Stop-hook block
and the ``cw result emit`` refusal while a job is live.

Jobs are launched by the real ``.claude/scripts/gate_job.py`` (through the
``gate_jobs`` fixture), so the marker's reading of the job layout is pinned
against the script that writes it. Platform-sensitive: real process groups and
flocks.
"""

from __future__ import annotations

import json
import shlex
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner

from cw.cli import main
from cw.cli.stop_hook import StopEarlyReturn
from cw.cli.stop_hook.gate_wait import block_for_live_gate_job
from cw.config import load_state, save_state
from cw.events import read_events
from cw.gate_job_marker import LiveGateJob, live_gate_jobs
from cw.models import (
    AGENT_SPAWN_UNRESOLVED_COUNT_KEY,
    HOOK_CONTEXT_RELATIVE_PATH,
    STAGED_EMIT_RESULT_KEY,
    OrchestratorEventType,
)
from tests._reconcile_helpers import _shipped_salvage_payload
from tests._shared.gate_job_fixtures import GATE_JOB_SCRIPT, GATE_JOBS_DIR
from tests._shared.lock_helpers import _hold_flock
from tests._shared.stop_hook_context import (
    _invoke_hook_command,
    _read_stamp,
    _seed_session,
    _stop_payload,
    _write_hook_context_file,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from tests._shared.gate_job_fixtures import GateJobs

pytestmark = pytest.mark.platform_sensitive

SESSION_ID = "sess940g"
_SCRIPT = shlex.quote(str(GATE_JOB_SCRIPT.resolve()))
_NO_STATE = "No session state was modified."


def _stop_reason(name: str, job_id: str) -> str:
    return (
        f"cw: gate job '{name}' ({job_id}) is still running, so this turn cannot "
        f"end yet. Wait for it with `python3 {_SCRIPT} run --job {job_id}` (Bash "
        "tool timeout 200000) and repeat while it prints CW_GATE_JOB_PENDING. If "
        "a subagent of yours started this gate, do not collect it: run "
        f"`python3 {_SCRIPT} run --job {job_id} --wait-only` instead, repeat "
        "while it prints CW_GATE_JOB_PENDING, and leave the result to that "
        "subagent."
    )


def _emit_refusal(name: str, job_id: str) -> str:
    return (
        f"cw result emit refused: gate job '{name}' ({job_id}) is still running "
        "in this session's worktree. Wait for it with "
        f"`python3 {_SCRIPT} run --job {job_id}` (add `--wait-only` if a "
        "subagent of yours started it), then emit again."
    )


def _session_repo(
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    *,
    headless: bool = True,
) -> Path:
    """The seeded DAEMON session's worktree, as a git repo with its context."""
    session = _seed_session(tmp_path)
    worktree = make_git_repo("worktree")
    assert session.worktree_path == worktree
    _write_hook_context_file(
        worktree, workspace_path=session.workspace_path, headless=headless
    )
    return worktree


def _stage_emit_flag(worktree: Path) -> None:
    path = worktree / HOOK_CONTEXT_RELATIVE_PATH
    context = json.loads(path.read_text(encoding="utf-8"))
    context[STAGED_EMIT_RESULT_KEY] = True
    path.write_text(json.dumps(context), encoding="utf-8")


def _early_return_reasons() -> list[object]:
    return [
        event.payload["reason"]
        for event in read_events(
            event_types=[OrchestratorEventType.SESSION_STOP_HOOK_EARLY_RETURN]
        )
    ]


def _bg(n: int) -> list[dict[str, object]]:
    return [{"id": f"bg-{i}", "type": "agent"} for i in range(n)]


class TestLiveGateJobs:
    """Drift pin: the marker reads the layout the real script writes."""

    def test_running_job_is_live(
        self, gate_jobs: GateJobs, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("repo")
        job_id = gate_jobs.start(repo, "lint", gate_jobs.command("live"))

        [job] = live_gate_jobs(repo)

        assert isinstance(job, LiveGateJob)
        assert (job.job_id, job.name) == (job_id, "lint")
        assert job.script == str(GATE_JOB_SCRIPT.resolve())

    def test_finished_job_is_not_live(
        self, gate_jobs: GateJobs, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("repo")
        job_id = gate_jobs.start(repo, "lint", gate_jobs.command("done"))
        gate_jobs.release("done")
        gate_jobs.wait_exited(repo, job_id)

        assert live_gate_jobs(repo) == []

    def test_oldest_job_comes_first(
        self, gate_jobs: GateJobs, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("repo")
        first = gate_jobs.start(repo, "lint", gate_jobs.command("one"))
        second = gate_jobs.start(repo, "types", gate_jobs.command("two"))

        assert [job.job_id for job in live_gate_jobs(repo)] == [first, second]

    def test_lost_job_with_a_free_lock_is_not_live(self, tmp_path: Path) -> None:
        directory = tmp_path / GATE_JOBS_DIR / ("a" * 32)
        directory.mkdir(parents=True)
        (directory / "job.json").write_text(
            json.dumps({"name": "lint", "script": "/x/gate_job.py", "started": 1.0})
        )
        (directory / "lock").write_text("")

        assert live_gate_jobs(tmp_path) == []

    @pytest.mark.parametrize(
        "body",
        [
            "{not json",
            "[]",
            json.dumps({"name": "lint", "started": 1.0}),
            json.dumps({"name": "lint", "script": "/x", "started": "soon"}),
            json.dumps({"name": "lint", "script": "/x", "started": True}),
        ],
    )
    def test_corrupt_job_json_is_ignored_even_with_a_held_lock(
        self, tmp_path: Path, body: str
    ) -> None:
        directory = tmp_path / GATE_JOBS_DIR / ("b" * 32)
        directory.mkdir(parents=True)
        (directory / "job.json").write_text(body)

        with _hold_flock(directory / "lock"):
            assert live_gate_jobs(tmp_path) == []

    def test_held_lock_with_exit_json_is_not_live(self, tmp_path: Path) -> None:
        directory = tmp_path / GATE_JOBS_DIR / ("c" * 32)
        directory.mkdir(parents=True)
        (directory / "job.json").write_text(
            json.dumps({"name": "lint", "script": "/x/gate_job.py", "started": 1.0})
        )
        (directory / "exit.json").write_text(json.dumps({"code": 0}))

        with _hold_flock(directory / "lock"):
            assert live_gate_jobs(tmp_path) == []

    def test_held_lock_with_valid_job_is_live(self, tmp_path: Path) -> None:
        directory = tmp_path / GATE_JOBS_DIR / ("d" * 32)
        directory.mkdir(parents=True)
        (directory / "job.json").write_text(
            json.dumps({"name": "push", "script": "/x/gate_job.py", "started": 2})
        )
        (tmp_path / GATE_JOBS_DIR / "not-a-job").mkdir()

        with _hold_flock(directory / "lock"):
            assert live_gate_jobs(tmp_path) == [
                LiveGateJob("d" * 32, "push", "/x/gate_job.py", 2.0)
            ]

    def test_no_state_directory_means_no_jobs(self, tmp_path: Path) -> None:
        assert live_gate_jobs(tmp_path) == []

    def test_missing_lock_file_is_not_live(self, tmp_path: Path) -> None:
        directory = tmp_path / GATE_JOBS_DIR / ("e" * 32)
        directory.mkdir(parents=True)
        (directory / "job.json").write_text(
            json.dumps({"name": "lint", "script": "/x/gate_job.py", "started": 1.0})
        )

        assert live_gate_jobs(tmp_path) == []


class TestStopHookBlock:
    @pytest.mark.parametrize("bg_count", [0, 2])
    def test_live_job_blocks_the_turn(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        gate_jobs: GateJobs,
        make_git_repo: Callable[..., Path],
        bg_count: int,
    ) -> None:
        worktree = _session_repo(tmp_path, make_git_repo)
        job_id = gate_jobs.start(worktree, "tests", gate_jobs.command("stop"))
        before = load_state().model_dump()

        result = _invoke_hook_command(
            "signal-stop", _stop_payload(worktree, background_tasks=_bg(bg_count))
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == {
            "decision": "block",
            "reason": _stop_reason("tests", job_id),
        }
        assert load_state().model_dump() == before
        assert _early_return_reasons() == [StopEarlyReturn.GATE_JOB_RUNNING.value]
        if bg_count:
            assert _read_stamp(worktree)[AGENT_SPAWN_UNRESOLVED_COUNT_KEY] == bg_count

    def test_foreign_hook_is_not_held_on_the_owners_job(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        gate_jobs: GateJobs,
        make_git_repo: Callable[..., Path],
    ) -> None:
        """A ``claude -p`` reviewer in the worktree does not wait (#4595)."""
        worktree = _session_repo(tmp_path, make_git_repo)
        gate_jobs.start(worktree, "tests", gate_jobs.command("foreign"))
        state = load_state()
        session = next(s for s in state.sessions if s.id == SESSION_ID)
        session.surface_ref = "abcdef12"
        save_state(state)

        result = _invoke_hook_command("signal-stop", _stop_payload(worktree))

        assert result.exit_code == 0, result.output
        assert result.output == ""
        assert _early_return_reasons() == [StopEarlyReturn.STALE_CLAUDE_SESSION.value]

    def test_event_reason_is_gate_job_running(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        gate_jobs: GateJobs,
        make_git_repo: Callable[..., Path],
    ) -> None:
        worktree = _session_repo(tmp_path, make_git_repo)
        gate_jobs.start(worktree, "tests", gate_jobs.command("event"))

        _invoke_hook_command("signal-stop", _stop_payload(worktree))

        [event] = read_events(
            event_types=[OrchestratorEventType.SESSION_STOP_HOOK_EARLY_RETURN]
        )
        assert event.payload["reason"] == "gate_job_running"
        assert event.payload["session_id"] == SESSION_ID
        assert "origin" not in event.payload

    def test_repeated_fires_keep_blocking(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        gate_jobs: GateJobs,
        make_git_repo: Callable[..., Path],
    ) -> None:
        worktree = _session_repo(tmp_path, make_git_repo)
        job_id = gate_jobs.start(worktree, "tests", gate_jobs.command("again"))

        outputs = [
            _invoke_hook_command("signal-stop", _stop_payload(worktree)).output
            for _ in range(4)
        ]

        expected = {"decision": "block", "reason": _stop_reason("tests", job_id)}
        assert [json.loads(output) for output in outputs] == [expected] * 4

    def test_no_block_when_not_headless(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        gate_jobs: GateJobs,
        make_git_repo: Callable[..., Path],
    ) -> None:
        worktree = _session_repo(tmp_path, make_git_repo, headless=False)
        gate_jobs.start(worktree, "tests", gate_jobs.command("user"))

        result = _invoke_hook_command("signal-stop", _stop_payload(worktree))

        assert result.exit_code == 0, result.output
        assert "decision" not in result.output
        assert "gate_job_running" not in _early_return_reasons()

    def test_no_block_when_a_result_is_staged(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        gate_jobs: GateJobs,
        make_git_repo: Callable[..., Path],
    ) -> None:
        worktree = _session_repo(tmp_path, make_git_repo)
        gate_jobs.start(worktree, "tests", gate_jobs.command("staged"))
        _stage_emit_flag(worktree)

        result = _invoke_hook_command("signal-stop", _stop_payload(worktree))

        assert "CW_GATE_JOB_PENDING" not in result.output
        assert "gate_job_running" not in _early_return_reasons()

    def test_finished_job_leaves_the_background_deferral_unchanged(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        gate_jobs: GateJobs,
        make_git_repo: Callable[..., Path],
    ) -> None:
        worktree = _session_repo(tmp_path, make_git_repo)
        job_id = gate_jobs.start(worktree, "tests", gate_jobs.command("finish"))
        gate_jobs.release("finish")
        gate_jobs.wait_exited(worktree, job_id)

        result = _invoke_hook_command(
            "signal-stop", _stop_payload(worktree, background_tasks=_bg(1))
        )

        assert result.exit_code == 0, result.output
        assert result.output == ""
        assert _early_return_reasons() == ["background_tasks_pending"]

    def test_helper_returns_false_without_a_live_job(self, tmp_path: Path) -> None:
        assert block_for_live_gate_job({"headless": True}, str(tmp_path)) is False


class TestResultEmitRefusal:
    def _emit(self, payload: dict[str, Any]) -> Any:
        return CliRunner().invoke(
            main,
            ["result", "emit", "-", "--session-id", SESSION_ID],
            input=json.dumps(payload),
        )

    def test_refused_while_live_then_recorded_after(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        gate_jobs: GateJobs,
        make_git_repo: Callable[..., Path],
    ) -> None:
        worktree = _session_repo(tmp_path, make_git_repo)
        job_id = gate_jobs.start(worktree, "tests", gate_jobs.command("emit"))
        payload = _shipped_salvage_payload("940")

        refused = self._emit(payload)

        assert refused.exit_code == 1
        assert refused.output == f"{_emit_refusal('tests', job_id)}\n{_NO_STATE}\n"
        session = next(s for s in load_state().sessions if s.id == SESSION_ID)
        assert session.last_result is None

        gate_jobs.release("emit")
        gate_jobs.wait_exited(worktree, job_id)
        recorded = self._emit(payload)

        assert recorded.exit_code == 0, recorded.output
        assert f"Recorded result for session {SESSION_ID}" in recorded.output

    def test_already_recorded_short_circuit_wins(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        gate_jobs: GateJobs,
        make_git_repo: Callable[..., Path],
    ) -> None:
        worktree = _session_repo(tmp_path, make_git_repo)
        gate_jobs.start(worktree, "tests", gate_jobs.command("short"))
        state = load_state()
        session = next(s for s in state.sessions if s.id == SESSION_ID)
        session.last_result = {"status": "shipped"}
        save_state(state)

        result = self._emit(_shipped_salvage_payload("940"))

        assert result.exit_code == 0, result.output
        assert "Result already recorded" in result.output
        assert "gate job" not in result.output

    def test_session_without_worktree_is_not_checked(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _seed_session(tmp_path)
        state = load_state()
        session = next(s for s in state.sessions if s.id == SESSION_ID)
        session.worktree_path = None
        save_state(state)

        result = self._emit(_shipped_salvage_payload("940"))

        assert result.exit_code == 0, result.output
        assert "gate job" not in result.output
