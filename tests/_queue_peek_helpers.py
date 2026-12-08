"""Shared test helpers for the split ``cw.queue_peek`` test suite (#2793).

Transcript writers, sentinel builders, task factories and the path-redirect
helper used by two or more of the ``test_queue_peek_*.py`` files. This module
has no ``test_`` prefix, so pytest does not collect it (same convention as
``tests/_reconcile_helpers.py``); each test module imports what it uses.

``redirect_peek_paths`` patches ``CLAUDE_PROJECTS`` / ``CW_STATE`` on
``cw.queue_peek.locate``, the module whose functions read them. The package
re-exports are snapshots: patching them there no longer reaches any reader.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cw.models import DEFAULT_STAGE, QueueItemStatus, Stage, TicketTask
from cw.queue_peek import locate
from tests._shared.session_seeding import _make_ticket_task as _cw_make_ticket_task

if TYPE_CHECKING:
    import pytest

NOW = dt.datetime(2026, 6, 20, 12, 0, 0, tzinfo=dt.UTC)


def redirect_peek_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Redirect ``locate.CLAUDE_PROJECTS`` and ``locate.CW_STATE`` to tmp_path.

    find_transcript_for_ticket's worktree_path branch resolves the project
    dir via cw._util.claude_project_dir(), which calls Path.home() directly
    rather than reading CLAUDE_PROJECTS (GH #1736). That branch needs no
    patch here: the autouse ``_isolate_home`` fixture already points HOME at
    a per-test directory for every test (#1756).
    """
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    state_file = tmp_path / "sessions.json"
    monkeypatch.setattr(locate, "CLAUDE_PROJECTS", projects_dir)
    monkeypatch.setattr(locate, "CW_STATE", state_file)


def count_state_reads(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Record every ``Path.read_text`` call that targets ``locate.CW_STATE``.

    Wraps ``Path.read_text`` and delegates to the real method. ``CW_STATE`` is
    resolved at call time, so the count honors ``redirect_peek_paths``. Returns
    the live list: its length is the number of sessions.json reads so far.
    """
    reads: list[Path] = []
    real = Path.read_text

    def counting(
        self: Path, encoding: str | None = None, errors: str | None = None
    ) -> str:
        if self == locate.CW_STATE:
            reads.append(self)
        return real(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", counting)
    return reads


def make_jsonl(
    proj_dir: Path, session_uuid: str, first_ts: str, first_text: str
) -> Path:
    """Create a minimal transcript jsonl at proj_dir/{session_uuid}.jsonl."""
    proj_dir.mkdir(parents=True, exist_ok=True)
    jsonl = proj_dir / f"{session_uuid}.jsonl"
    with jsonl.open("w") as f:
        f.write(json.dumps({"type": "init", "sessionId": session_uuid}) + "\n")
        f.write(
            json.dumps(
                {
                    "type": "user",
                    "sessionId": session_uuid,
                    "timestamp": first_ts,
                    "message": {"content": first_text},
                }
            )
            + "\n"
        )
    return jsonl


def write_sessions(state_file: Path, sessions: list[dict[str, Any]]) -> None:
    state_file.write_text(json.dumps({"sessions": sessions}))


def make_ticket_task(
    ticket_id: str = "T-1",
    session_id: str | None = "abc12345",
    client: str = "test",
    attempts: int = 1,
    unproductive_attempts: int = 1,
    worktree_path: Path | None = None,
    stage_high_water: Stage | None = None,
    stage: Stage = DEFAULT_STAGE,
    pr_url: str | None = None,
    adopted_pr_url: str | None = None,
    branch: str | None = None,
) -> TicketTask:
    return _cw_make_ticket_task(
        ticket_id=ticket_id,
        client=client,
        status=QueueItemStatus.RUNNING,
        session_id=session_id,
        attempts=attempts,
        unproductive_attempts=unproductive_attempts,
        worktree_path=worktree_path,
        stage_high_water=stage_high_water,
        stage=stage,
        pr_url=pr_url,
        adopted_pr_url=adopted_pr_url,
        branch=branch,
    )


def tool_result_record(
    content: object,
    tool_use_id: object = "tu1",
    *,
    ts: str = "2026-06-01T10:03:00Z",
    is_error: bool = False,
) -> dict[str, Any]:
    """A user record holding one ``tool_result`` block for *tool_use_id*.

    ``is_error`` is always emitted, as real Claude Code records carry it.
    """
    return {
        "type": "user",
        "timestamp": ts,
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": content,
                    "is_error": is_error,
                }
            ]
        },
    }


def bash_create_use(
    tool_use_id: str, command: str, ts: str = "2026-06-01T10:02:00Z"
) -> dict[str, Any]:
    """An assistant record holding one Bash ``tool_use`` block running *command*."""
    return {
        "type": "assistant",
        "timestamp": ts,
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": tool_use_id,
                    "name": "Bash",
                    "input": {"command": command},
                }
            ]
        },
    }


def make_transcript(path: Path, records: list[dict[str, Any]]) -> None:
    with path.open("w") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def sentinel_payload(
    ticket_id: str = "T-999",
    status: str = "review_pending_approval",
    stage: str = "stage3_review",
    pr: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a minimal valid AutoDevResult payload for sentinel tests."""
    _scope = {
        "tier": "small",
        "files": 2,
        "lines_estimate": 50,
        "lines_actual": 52,
        "forbidden_touched": False,
    }
    _health = {
        "lowest_agent_confidence": "HIGH",
        "any_incomplete_risk": False,
        "shortcuts": [],
        "recommendation": "PROCEED",
        "downgrade_applied": False,
        "fix_loop_escalated": False,
    }
    return {
        "schema_version": 4,
        "ticket_id": ticket_id,
        "status": status,
        "stage_reached": stage,
        "scope": _scope,
        "plan_source": "github_issue_existing",
        "branch": f"dev/{ticket_id.lower()}",
        "commits": ["abc"] if pr else [],
        "pr": pr,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": _health,
        "friction_highlights": [],
        "blocker": None,
        "next_actions": [],
    }


def sentinel_text(payload: dict[str, Any]) -> str:
    return f"<<<AUTO_DEV_RESULT\n{json.dumps(payload)}\nAUTO_DEV_RESULT>>>"
