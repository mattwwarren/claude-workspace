"""Native plan-station evidence for a returned plan (#4042, Constraint 26).

Fixtures mirror the record shapes the Claude Code harness writes: a parent
transcript with Agent ``tool_use`` blocks, and per-subagent ``.meta.json`` and
``.jsonl`` files whose Read results carry ``toolUseResult.file``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cw.dev_queue.plan_station_evidence import (
    PLAN_REVIEWER,
    PLAN_SOUNDNESS_REVIEWER,
    native_stations_reviewed,
    normalize_plan_text,
    reviewer_final_message,
)
from cw.models import Session, SessionPurpose
from tests._shared.scope_park_builders import (
    PARK_CLAUDE_SESSION,
    PlanStationHarness,
)

_SINCE = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
_PLAN = "# Plan: example\n\n## Files Modified\n\n- src/example.py\n"
_MARKED = (
    "<!-- plan-spec-reviewed: 2026-12-01 v2 -->\n"
    "<!-- plan-soundness-reviewed: 2026-12-01 v1 -->\n\n" + _PLAN
)


def _harness(worktree: Path) -> PlanStationHarness:
    return PlanStationHarness(worktree, plan=_PLAN, since=_SINCE)


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    tree = tmp_path / "wt"
    tree.mkdir()
    return tree


def _session(worktree: Path, *, csid: str | None = PARK_CLAUDE_SESSION) -> Session:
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
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")

    assert native_stations_reviewed(_session(worktree), _MARKED, since=_SINCE)


def test_chunked_reads_are_reassembled(worktree: Path) -> None:
    harness = _harness(worktree)
    total = len(_PLAN.split("\n"))
    harness.spawn(PLAN_REVIEWER, "a1", reads=[("/p.md", 1, 3), ("/p.md", 4, total - 3)])
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")

    assert native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_partial_read_is_not_evidence(worktree: Path) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1", reads=[("/p.md", 1, 3)])
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_copied_markers_without_station_records_are_not_evidence(
    worktree: Path,
) -> None:
    _harness(worktree)

    assert not native_stations_reviewed(_session(worktree), _MARKED, since=_SINCE)


def test_one_station_alone_is_not_evidence(worktree: Path) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_unfinished_station_is_not_evidence(worktree: Path) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2", finished=False)

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_station_spawned_before_the_episode_is_not_evidence(worktree: Path) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1", minutes=-5)
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_review_of_other_text_is_not_evidence(worktree: Path) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1", text=_PLAN + "\n- src/other.py\n")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_meta_type_must_match_the_spawn(worktree: Path) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2", meta_type=PLAN_REVIEWER)

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_unreadable_meta_is_not_evidence(worktree: Path) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")
    (harness.subagents / "agent-a2.meta.json").write_text("{", encoding="utf-8")

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_missing_transcript_or_worktree_is_not_evidence(worktree: Path) -> None:
    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)
    unbound = _session(worktree).model_copy(update={"worktree_path": None})
    assert not native_stations_reviewed(unbound, _PLAN, since=_SINCE)


def test_empty_plan_is_not_evidence(worktree: Path) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1", text="")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2", text="")

    assert not native_stations_reviewed(_session(worktree), "\n", since=_SINCE)


def test_malformed_records_are_skipped(worktree: Path) -> None:
    harness = _harness(worktree)
    with harness.parent.open("a", encoding="utf-8") as handle:
        handle.write("not json\n[1]\n")
        handle.write(json.dumps({"type": "assistant", "timestamp": "bad"}) + "\n")
        handle.write(
            json.dumps({"type": "assistant", "timestamp": "2026-12-01T10:30:00"}) + "\n"
        )
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")

    assert native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


# The euro sign (e2 82 ac) cut after two bytes: what a killed worker leaves.
_CUT_MULTIBYTE = b'{"type": "assistant", "x": "\xe2\x82'


def test_parent_transcript_cut_inside_a_multibyte_character_is_not_evidence(
    worktree: Path,
) -> None:
    harness = _harness(worktree)
    valid = json.dumps(harness.record("parent_record")).encode("utf-8")
    harness.parent.write_bytes(valid + b"\n" + _CUT_MULTIBYTE)

    assert native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE) is False


def test_subagent_read_record_cut_inside_a_multibyte_character_is_not_evidence(
    worktree: Path,
) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")
    (harness.subagents / "agent-a2.jsonl").write_bytes(_CUT_MULTIBYTE)

    assert native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE) is False


def test_an_undecodable_tail_after_a_complete_pair_is_skipped_like_any_bad_line(
    worktree: Path,
) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")
    for transcript in (harness.parent, harness.subagents / "agent-a1.jsonl"):
        with transcript.open("ab") as handle:
            handle.write(_CUT_MULTIBYTE)

    assert native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE) is True


def test_normalize_drops_only_bookkeeping_lines() -> None:
    text = "<!-- plan-stage-scan-round: 1 -->\n<!-- keep -->\nbody  \n\n"
    assert normalize_plan_text(text) == "<!-- keep -->\nbody"


def test_normalize_drops_the_scope_tier_stamp_and_its_framing() -> None:
    stamped = (
        "# Plan: example\n\n<!-- plan-spec-reviewed: 2026-12-01 v2 -->\n\n"
        "**Scope tier:** small (1 files, ~10 lines, forbidden_touched=false)\n\n"
        "## Files Modified\n\n\n- src/example.py\n"
    )
    assert normalize_plan_text(stamped) == normalize_plan_text(_PLAN)
    assert "**Scope tier:** small" in normalize_plan_text("**Scope tier:** small x y")


def test_a_final_plan_stamped_after_review_is_still_the_reviewed_plan(
    worktree: Path,
) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")
    final = _MARKED.replace(
        "## Files Modified",
        "**Scope tier:** small (1 files, ~10 lines, forbidden_touched=false)\n\n"
        "## Files Modified",
    )

    assert native_stations_reviewed(_session(worktree), final, since=_SINCE)


def test_paging_that_skips_the_empty_tail_line_is_complete(worktree: Path) -> None:
    harness = _harness(worktree)
    total = len(_PLAN.split("\n"))
    harness.spawn(PLAN_REVIEWER, "a1", reads=[("/p.md", 1, 2), ("/p.md", 3, total - 3)])
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")

    assert native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_an_unread_non_empty_last_line_is_not_reviewed(worktree: Path) -> None:
    text = _PLAN.rstrip("\n")
    harness = PlanStationHarness(worktree, plan=text, since=_SINCE)
    total = len(text.split("\n"))
    harness.spawn(PLAN_REVIEWER, "a1", reads=[("/p.md", 1, total - 1)])
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")

    assert not native_stations_reviewed(_session(worktree), text, since=_SINCE)


def test_odd_record_shapes_are_ignored(worktree: Path) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")
    sidechain = harness.record("parent_record")
    sidechain["isSidechain"] = True
    no_stamp = harness.record("parent_record")
    no_stamp["timestamp"] = None
    with harness.parent.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(sidechain) + "\n" + json.dumps(no_stamp) + "\n")
    odd_read = harness.record("read_record")
    odd_result = odd_read["toolUseResult"]
    assert isinstance(odd_result, dict)
    odd_result["file"]["startLine"] = None
    other_tool = harness.record("read_record")
    other_tool["toolUseResult"] = {"stdout": "x"}
    with (harness.subagents / "agent-a1.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(odd_read) + "\n" + json.dumps(other_tool) + "\n")

    assert native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_unreadable_subagent_transcript_is_not_evidence(worktree: Path) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")
    transcript = harness.subagents / "agent-a2.jsonl"
    transcript.unlink()
    transcript.mkdir()

    assert not native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


def test_unreadable_parent_transcript_is_not_evidence(worktree: Path) -> None:
    harness = _harness(worktree)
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
    harness = _harness(worktree)
    total = len(_PLAN.split("\n"))
    harness.spawn(PLAN_REVIEWER, "a1", reads=[("/p.md", 3, total - 2)])
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")
    head = harness.record("read_record")
    head_result = head["toolUseResult"]
    assert isinstance(head_result, dict)
    head_result["file"] = {
        "filePath": "/p.md",
        "content": "\n".join(_PLAN.split("\n")[:2]) + "\n",
        "startLine": 1,
        "numLines": 2,
        "totalLines": total,
    }
    with (harness.subagents / "agent-a1.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(head) + "\n")

    assert native_stations_reviewed(_session(worktree), _PLAN, since=_SINCE)


# --- reviewer_final_message (RFC 0024 P8) --------------------------------------

#: A captured subagent final assistant record (Claude Code 2.1.241), values
#: redacted; the shape, nulls and extra keys are as the harness wrote them.
_FINAL_RECORD: dict[str, object] = json.loads(
    '{"parentUuid": "REDACTED", "isSidechain": true, "agentId": "REDACTED",'
    ' "message": {"model": "claude-sonnet-5", "id": "REDACTED", "type": "message",'
    ' "role": "assistant", "content": [{"type": "text", "text": "REDACTED"}],'
    ' "stop_reason": "end_turn", "stop_sequence": null, "stop_details": null,'
    ' "usage": {"input_tokens": 2, "cache_creation_input_tokens": 2481,'
    ' "cache_read_input_tokens": 75819, "output_tokens": 2044,'
    ' "output_tokens_details": {"thinking_tokens": 1172}, "server_tool_use":'
    ' {"web_search_requests": 0, "web_fetch_requests": 0}, "service_tier":'
    ' "REDACTED", "cache_creation": {"ephemeral_1h_input_tokens": 0,'
    ' "ephemeral_5m_input_tokens": 2481}, "inference_geo": "REDACTED",'
    ' "iterations": [{"input_tokens": 2, "output_tokens": 2044,'
    ' "cache_read_input_tokens": 75819, "cache_creation_input_tokens": 2481,'
    ' "cache_creation": {"ephemeral_5m_input_tokens": 2481,'
    ' "ephemeral_1h_input_tokens": 0}, "type": "message"}], "speed": "REDACTED"},'
    ' "diagnostics": null}, "requestId": "REDACTED", "attributionAgent": "REDACTED",'
    ' "attributionSkill": "REDACTED", "type": "assistant", "uuid": "REDACTED",'
    ' "timestamp": "2026-08-24T12:44:34.901Z", "effort": "REDACTED",'
    ' "userType": "external", "entrypoint": "cli", "cwd": "REDACTED",'
    ' "sessionId": "REDACTED", "version": "2.1.241", "gitBranch": "REDACTED",'
    ' "slug": "REDACTED"}'
)


def _say(harness: PlanStationHarness, agent_id: str, text: str, minutes: int) -> None:
    record = json.loads(json.dumps(_FINAL_RECORD))
    message = record["message"]
    message["content"][0]["text"] = text
    stamp = _SINCE + timedelta(minutes=minutes)
    record["timestamp"] = stamp.isoformat().replace("+00:00", "Z")
    path = harness.subagents / f"agent-{agent_id}.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def test_reviewer_final_message_reads_the_last_assistant_text(worktree: Path) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    _say(harness, "a1", "thinking out loud", 6)
    _say(harness, "a1", '{"reviewer_role": "Plan Reviewer"}', 7)
    message = reviewer_final_message(_session(worktree), _MARKED, since=_SINCE)
    assert message == '{"reviewer_role": "Plan Reviewer"}'


def _hand_back(
    harness: PlanStationHarness, agent_id: str, text: str, minutes: int
) -> None:
    record = json.loads(json.dumps(_FINAL_RECORD))
    record["message"]["content"] = [
        {
            "type": "tool_use",
            "id": "tu1",
            "name": "SubagentHandback",
            "input": {"message": text},
        }
    ]
    record["timestamp"] = (
        (_SINCE + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")
    )
    path = harness.subagents / f"agent-{agent_id}.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def test_reviewer_final_message_reads_a_subagent_handback(worktree: Path) -> None:
    """A report handed back through SubagentHandback is the reviewer's message."""
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    _say(harness, "a1", "thinking out loud", 6)
    _hand_back(harness, "a1", '{"reviewer_role": "Plan Reviewer"}', 7)
    message = reviewer_final_message(_session(worktree), _MARKED, since=_SINCE)
    assert message == '{"reviewer_role": "Plan Reviewer"}'


def test_a_handback_wins_over_later_assistant_text(worktree: Path) -> None:
    """Text written after the handback does not replace the handed-back report."""
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    _hand_back(harness, "a1", '{"reviewer_role": "Plan Reviewer"}', 7)
    _say(harness, "a1", "Report delivered.", 8)
    message = reviewer_final_message(_session(worktree), _MARKED, since=_SINCE)
    assert message == '{"reviewer_role": "Plan Reviewer"}'


def test_reviewer_final_message_takes_the_newest_reviewer(worktree: Path) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1", minutes=5)
    _say(harness, "a1", "older", 6)
    harness.spawn(PLAN_REVIEWER, "a2", minutes=8)
    _say(harness, "a2", "newer", 9)
    assert reviewer_final_message(_session(worktree), _PLAN, since=_SINCE) == "newer"


@pytest.mark.parametrize(
    "case", ["unfinished", "other_plan", "forged_type", "forged_meta", "soundness"]
)
def test_reviewer_final_message_is_absent_without_evidence(
    worktree: Path, case: str
) -> None:
    harness = _harness(worktree)
    if case == "unfinished":
        harness.spawn(PLAN_REVIEWER, "a1", finished=False)
    elif case == "other_plan":
        harness.spawn(PLAN_REVIEWER, "a1", text="# Plan: other\n")
    elif case == "forged_type":
        harness.spawn(PLAN_REVIEWER, "a1", meta_type=PLAN_SOUNDNESS_REVIEWER)
    elif case == "forged_meta":
        harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a1", meta_type=PLAN_REVIEWER)
    else:
        harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a1")
    _say(harness, "a1", "{}", 6)
    assert reviewer_final_message(_session(worktree), _PLAN, since=_SINCE) is None


def test_reviewer_final_message_needs_a_text_and_a_session(worktree: Path) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    session = _session(worktree)
    assert reviewer_final_message(session, _PLAN, since=_SINCE) is None
    assert reviewer_final_message(session, "", since=_SINCE) is None
    later = _SINCE + timedelta(hours=1)
    _say(harness, "a1", "{}", 6)
    assert reviewer_final_message(session, _PLAN, since=later) is None
    detached = session.model_copy(update={"worktree_path": None})
    assert reviewer_final_message(detached, _PLAN, since=_SINCE) is None


@pytest.mark.parametrize("broken", ["meta", "transcript", "parent"])
def test_reviewer_final_message_skips_unreadable_records(
    worktree: Path, broken: str
) -> None:
    harness = _harness(worktree)
    harness.spawn(PLAN_REVIEWER, "a1")
    _say(harness, "a1", "{}", 6)
    if broken == "meta":
        (harness.subagents / "agent-a1.meta.json").write_text("{", encoding="utf-8")
    elif broken == "transcript":
        transcript = harness.subagents / "agent-a1.jsonl"
        transcript.unlink()
        transcript.mkdir()
    else:
        harness.parent.chmod(0)
    try:
        assert reviewer_final_message(_session(worktree), _PLAN, since=_SINCE) is None
    finally:
        harness.parent.chmod(0o600)
