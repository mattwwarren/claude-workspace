"""Native plan-station evidence for a returned plan (#4042, Constraint 26).

Fixtures mirror the record shapes the Claude Code harness writes: a parent
transcript with Agent ``tool_use`` blocks, and per-subagent ``.meta.json`` and
``.jsonl`` files whose Read results carry ``toolUseResult.file``.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cw._util import claude_project_dir
from cw.dev_queue.plan_station_evidence import (
    PLAN_REVIEWER,
    PLAN_SOUNDNESS_REVIEWER,
    native_stations_reviewed,
    normalize_plan_text,
)
from cw.models import Session, SessionPurpose

_CAPTURED = json.loads(
    (Path(__file__).parent / "fixtures" / "claude_plan_station_records.json").read_text(
        encoding="utf-8"
    )
)
_CSID = "0f0e0d0c-1111-2222-3333-444455556666"
_SINCE = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
_PLAN = "# Plan: example\n\n## Files Modified\n\n- src/example.py\n"
_MARKED = (
    "<!-- plan-spec-reviewed: 2026-12-01 v2 -->\n"
    "<!-- plan-soundness-reviewed: 2026-12-01 v1 -->\n\n" + _PLAN
)


def _ts(minutes: int) -> str:
    return (_SINCE + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


class _Harness:
    """Writes harness-shaped records for one parent session."""

    def __init__(self, worktree: Path) -> None:
        self.project = claude_project_dir(worktree)
        self.subagents = self.project / _CSID / "subagents"
        self.subagents.mkdir(parents=True)
        self.parent = self.project / f"{_CSID}.jsonl"
        self.parent.write_text("", encoding="utf-8")

    def _append(self, path: Path, record: dict[str, object]) -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    def spawn(
        self,
        station: str,
        agent_id: str,
        *,
        minutes: int = 5,
        finished: bool = True,
        reads: list[tuple[str, int, int]] | None = None,
        text: str = _PLAN,
        meta_type: str | None = None,
    ) -> None:
        use_id = f"toolu_{agent_id}"
        parent = copy.deepcopy(_CAPTURED["parent_record"])
        parent["timestamp"] = _ts(minutes)
        block = parent["message"]["content"][0]
        block["id"] = use_id
        block["input"]["subagent_type"] = station
        self._append(self.parent, parent)
        meta = copy.deepcopy(_CAPTURED["meta"])
        meta.update(
            {
                "agentType": meta_type or station,
                "toolUseId": use_id,
                "finished": finished,
            }
        )
        (self.subagents / f"agent-{agent_id}.meta.json").write_text(
            json.dumps(meta), encoding="utf-8"
        )
        lines = text.split("\n")
        total = len(lines)
        transcript = self.subagents / f"agent-{agent_id}.jsonl"
        transcript.write_text("", encoding="utf-8")
        for path, start, count in reads or [("/tmp/plan-for-review.md", 1, total)]:
            record = copy.deepcopy(_CAPTURED["read_record"])
            record["toolUseResult"]["file"] = {
                "filePath": path,
                "content": "\n".join(lines[start - 1 : start - 1 + count]),
                "startLine": start,
                "numLines": count,
                "totalLines": total,
            }
            self._append(transcript, record)


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    tree = tmp_path / "wt"
    tree.mkdir()
    return tree


def _session(worktree: Path, *, csid: str | None = _CSID) -> Session:
    return Session(
        name="example/plan",
        client="example",
        purpose=SessionPurpose.IMPL,
        workspace_path=worktree,
        worktree_path=worktree,
        claude_session_id=csid,
        started_at=_SINCE,
    )


def test_completed_pair_over_final_plan_is_evidence(worktree: Path) -> None:
    harness = _Harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")

    assert native_stations_reviewed(_session(worktree), _MARKED, since=_SINCE)


def test_chunked_reads_are_reassembled(worktree: Path) -> None:
    harness = _Harness(worktree)
    total = len(_PLAN.split("\n"))
    harness.spawn(PLAN_REVIEWER, "a1", reads=[("/p.md", 1, 3), ("/p.md", 4, total - 3)])
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")

    assert native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_partial_read_is_not_evidence(worktree: Path) -> None:
    harness = _Harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1", reads=[("/p.md", 1, 3)])
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_copied_markers_without_station_records_are_not_evidence(
    worktree: Path,
) -> None:
    _Harness(worktree)

    assert not native_stations_reviewed(_session(worktree), _MARKED, since=_SINCE)


def test_one_station_alone_is_not_evidence(worktree: Path) -> None:
    harness = _Harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_unfinished_station_is_not_evidence(worktree: Path) -> None:
    harness = _Harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2", finished=False)

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_station_spawned_before_the_episode_is_not_evidence(worktree: Path) -> None:
    harness = _Harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1", minutes=-5)
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_review_of_other_text_is_not_evidence(worktree: Path) -> None:
    harness = _Harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1", text=_PLAN + "\n- src/other.py\n")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_meta_type_must_match_the_spawn(worktree: Path) -> None:
    harness = _Harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2", meta_type=PLAN_REVIEWER)

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_unreadable_meta_is_not_evidence(worktree: Path) -> None:
    harness = _Harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")
    (harness.subagents / "agent-a2.meta.json").write_text("{", encoding="utf-8")

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_missing_transcript_or_worktree_is_not_evidence(worktree: Path) -> None:
    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)
    unbound = _session(worktree).model_copy(update={"worktree_path": None})
    assert not native_stations_reviewed(unbound, _PLAN, since=_SINCE)


def test_empty_plan_is_not_evidence(worktree: Path) -> None:
    harness = _Harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1", text="")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2", text="")

    assert not native_stations_reviewed(_session(worktree), "\n", since=_SINCE)


def test_malformed_records_are_skipped(worktree: Path) -> None:
    harness = _Harness(worktree)
    with harness.parent.open("a", encoding="utf-8") as handle:
        handle.write("not json\n[1]\n")
        handle.write(json.dumps({"type": "assistant", "timestamp": "bad"}) + "\n")
        handle.write(
            json.dumps({"type": "assistant", "timestamp": "2026-12-01T10:30:00"}) + "\n"
        )
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")

    assert native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_normalize_drops_only_bookkeeping_lines() -> None:
    text = "<!-- plan-stage-scan-round: 1 -->\n<!-- keep -->\nbody  \n\n"
    assert normalize_plan_text(text) == "<!-- keep -->\nbody"


def test_odd_record_shapes_are_ignored(worktree: Path) -> None:
    harness = _Harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")
    sidechain = copy.deepcopy(_CAPTURED["parent_record"])
    sidechain["isSidechain"] = True
    no_stamp = copy.deepcopy(_CAPTURED["parent_record"])
    no_stamp["timestamp"] = None
    with harness.parent.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(sidechain) + "\n" + json.dumps(no_stamp) + "\n")
    odd_read = copy.deepcopy(_CAPTURED["read_record"])
    odd_read["toolUseResult"]["file"]["startLine"] = None
    other_tool = copy.deepcopy(_CAPTURED["read_record"])
    other_tool["toolUseResult"] = {"stdout": "x"}
    with (harness.subagents / "agent-a1.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(odd_read) + "\n" + json.dumps(other_tool) + "\n")

    assert native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_unreadable_subagent_transcript_is_not_evidence(worktree: Path) -> None:
    harness = _Harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")
    transcript = harness.subagents / "agent-a2.jsonl"
    transcript.unlink()
    transcript.mkdir()

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_unreadable_parent_transcript_is_not_evidence(worktree: Path) -> None:
    harness = _Harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")
    harness.parent.chmod(0)
    try:
        assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)
    finally:
        harness.parent.chmod(0o600)


def test_trailing_newline_in_an_earlier_chunk_does_not_clobber_a_line(
    worktree: Path,
) -> None:
    harness = _Harness(worktree)
    total = len(_PLAN.split("\n"))
    harness.spawn(PLAN_REVIEWER, "a1", reads=[("/p.md", 3, total - 2)])
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")
    head = copy.deepcopy(_CAPTURED["read_record"])
    head["toolUseResult"]["file"] = {
        "filePath": "/p.md",
        "content": "\n".join(_PLAN.split("\n")[:2]) + "\n",
        "startLine": 1,
        "numLines": 2,
        "totalLines": total,
    }
    with (harness.subagents / "agent-a1.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(head) + "\n")

    assert native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)
