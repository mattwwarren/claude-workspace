"""Tests for ``cw.queue_peek.waiting`` -- what an idle session is waiting on (#4636)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from cw.queue_peek.waiting import describe_wait
from tests._queue_peek_helpers import (
    NOW,
    hold_gate_job,
    make_ticket_task,
    write_agent_stamp,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from tests._shared.gate_job_fixtures import GateJobs

_BACKGROUND = "background work (subagent or shell) pending at its last turn end"


def _describe(
    worktree: Path | None = None,
    *,
    info: dict[str, Any] | None = None,
    session_id: str | None = "abc12345",
    parent_idle_min: float | None = 20.0,
) -> str | None:
    task = make_ticket_task(session_id=session_id, worktree_path=worktree)
    return describe_wait(task, info or {}, parent_idle_min=parent_idle_min, now=NOW)


def test_no_evidence_is_none(tmp_path: Path) -> None:
    assert _describe(tmp_path) is None


def test_missing_worktree_is_never_read_as_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with hold_gate_job(tmp_path / "None", "tests"):
        assert _describe(info={"worktree_path": None}) is None


class TestGateJob:
    @pytest.mark.platform_sensitive
    def test_real_running_job_counts_until_it_exits(
        self, gate_jobs: GateJobs, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("repo")
        job_id = gate_jobs.start(repo, "lint", gate_jobs.command("live"))
        assert _describe(repo) == "gate job `lint`"

        gate_jobs.release("live")
        gate_jobs.wait_exited(repo, job_id)
        assert _describe(repo) is None

    def test_worktree_comes_from_the_session_refs_when_the_task_has_none(
        self, tmp_path: Path
    ) -> None:
        with hold_gate_job(tmp_path, "tests"):
            assert (
                _describe(info={"worktree_path": str(tmp_path)}) == "gate job `tests`"
            )

    def test_task_worktree_wins_over_the_session_refs(self, tmp_path: Path) -> None:
        with hold_gate_job(tmp_path / "refs", "tests"):
            assert (
                _describe(
                    tmp_path / "task", info={"worktree_path": str(tmp_path / "refs")}
                )
                is None
            )


class TestPendingToolCall:
    @pytest.mark.parametrize(
        ("pending", "expected"),
        [
            (["Bash"], "tool call `Bash`"),
            (["Agent"], "subagent (Agent tool call)"),
            (["Task"], "subagent (Agent tool call)"),
            (["Bash", "Agent"], "tool call `Bash`, subagent (Agent tool call)"),
            (["Read", "Read"], "tool call `Read`"),
        ],
    )
    def test_open_calls_are_named(self, pending: list[str], expected: str) -> None:
        assert _describe(info={"pending_tools": pending}) == expected


class TestBackgroundWorkStamp:
    def test_fresh_owned_stamp_counts(self, tmp_path: Path) -> None:
        write_agent_stamp(tmp_path, minutes_ago=19)
        assert _describe(tmp_path) == _BACKGROUND

    def test_stamp_as_old_as_the_last_turn_counts(self, tmp_path: Path) -> None:
        write_agent_stamp(tmp_path, minutes_ago=20)
        assert _describe(tmp_path) == _BACKGROUND

    def test_stamp_older_than_the_last_assistant_turn_does_not(
        self, tmp_path: Path
    ) -> None:
        write_agent_stamp(tmp_path, minutes_ago=21)
        assert _describe(tmp_path) is None

    def test_foreign_session_does_not(self, tmp_path: Path) -> None:
        write_agent_stamp(tmp_path, minutes_ago=19, session_id="other999")
        assert _describe(tmp_path) is None

    def test_drained_stamp_does_not(self, tmp_path: Path) -> None:
        write_agent_stamp(tmp_path, minutes_ago=19, count=0)
        assert _describe(tmp_path) is None

    def test_task_without_a_session_never_matches_an_unowned_stamp(
        self, tmp_path: Path
    ) -> None:
        write_agent_stamp(tmp_path, minutes_ago=19, session_id=None)
        assert _describe(tmp_path, session_id=None) is None

    def test_unknown_parent_idle_never_counts_the_stamp(self, tmp_path: Path) -> None:
        write_agent_stamp(tmp_path, minutes_ago=19)
        assert _describe(tmp_path, parent_idle_min=None) is None


def test_every_observed_wait_is_joined(tmp_path: Path) -> None:
    write_agent_stamp(tmp_path, minutes_ago=19)
    with hold_gate_job(tmp_path, "tests"):
        assert (
            _describe(tmp_path, info={"pending_tools": ["Bash"]})
            == f"gate job `tests`, tool call `Bash`, {_BACKGROUND}"
        )
