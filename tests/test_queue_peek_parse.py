"""Tests for ``cw.queue_peek.parse`` -- transcript and sentinel parsing."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cw import queue_peek
from cw.auto_dev_result import AutoDevResult
from tests._opencode_helpers import (
    earlier_stage_then_final_log,
    framed,
    text_event,
    write_opencode_log,
)
from tests._queue_peek_helpers import (
    bash_create_use,
    make_transcript,
    sentinel_payload,
    sentinel_text,
    tool_result_record,
)

_MALFORMED = "<<<AUTO_DEV_RESULT\n{oops\nAUTO_DEV_RESULT>>>"


def _assistant_record(ts: str, *texts: str) -> dict[str, Any]:
    """Build one assistant record holding one ``text`` block per string."""
    return {
        "type": "assistant",
        "timestamp": ts,
        "message": {"content": [{"type": "text", "text": t} for t in texts]},
    }


def _pr_payload(number: int) -> dict[str, Any]:
    """Build a valid shipped payload naming PR *number*."""
    pr = {
        "number": number,
        "url": f"https://example.com/pr/{number}",
        "auto_merge": False,
        "base": "main",
    }
    return sentinel_payload(status="shipped", stage="stage5_post_create", pr=pr)


def _example_payload() -> dict[str, Any]:
    """Build the skill's documented worked-example payload (PROJ-1234, PR 42)."""
    payload = _pr_payload(42)
    payload["ticket_id"] = "PROJ-1234"
    payload["branch"] = "dev/proj-1234-fix"
    payload["plan_source"] = "none"
    return payload


def _placeholder_payload() -> dict[str, Any]:
    """Build a payload still carrying the doc-example placeholders."""
    payload = sentinel_payload()
    payload["ticket_id"] = "<ticket-id>"
    payload["status"] = "<stage_complete | blocked>"
    return payload


class TestParseTranscript:
    def test_empty_file_returns_all_nones(self, tmp_path: Path) -> None:
        p = tmp_path / "empty.jsonl"
        p.write_text("")
        result = queue_peek.parse_transcript(p)
        assert result["first_user_ts"] is None
        assert result["last_asst_ts"] is None
        assert result["last_sentinel_status"] is None
        assert result["last_sentinel_stage"] is None
        assert result["last_pr_number"] is None

    def test_extracts_user_and_assistant_timestamps(self, tmp_path: Path) -> None:
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "user",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {"content": "start"},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:05:00Z",
                    "message": {"content": []},
                },
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["first_user_ts"] == "2026-06-01T10:00:00Z"
        assert result["last_asst_ts"] == "2026-06-01T10:05:00Z"
        assert result["last_sentinel_status"] is None

    def test_first_user_ts_set_only_once(self, tmp_path: Path) -> None:
        """Multiple user messages: first_user_ts captures the earliest."""
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "user",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {"content": "first"},
                },
                {
                    "type": "user",
                    "timestamp": "2026-06-01T10:10:00Z",
                    "message": {"content": "second"},
                },
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["first_user_ts"] == "2026-06-01T10:00:00Z"

    def test_handles_bad_json_lines_gracefully(self, tmp_path: Path) -> None:
        p = tmp_path / "t.jsonl"
        user_line = json.dumps(
            {"type": "user", "timestamp": "2026-06-01T10:00:00Z", "message": {}}
        )
        asst_line = json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-06-01T10:01:00Z",
                "message": {"content": []},
            }
        )
        p.write_text(f"{user_line}\nnot valid json\n{asst_line}\n")
        result = queue_peek.parse_transcript(p)
        assert result["first_user_ts"] == "2026-06-01T10:00:00Z"
        assert result["last_asst_ts"] == "2026-06-01T10:01:00Z"

    def test_nonexistent_file_returns_all_nones(self, tmp_path: Path) -> None:
        """FileNotFoundError (OSError subclass) is caught and returns empty-ish dict."""
        result = queue_peek.parse_transcript(tmp_path / "nope.jsonl")
        assert result["first_user_ts"] is None
        assert result["last_sentinel_status"] is None

    def test_extracts_sentinel_via_auto_dev_result(self, tmp_path: Path) -> None:
        """Valid sentinel in assistant message updates last_sentinel fields."""
        text = sentinel_text(sentinel_payload())
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "user",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {"content": "start"},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:05:00Z",
                    "message": {"content": [{"type": "text", "text": text}]},
                },
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["last_sentinel_status"] == "review_pending_approval"
        assert result["last_sentinel_stage"] == "stage3_review"
        assert result["last_pr_number"] is None

    def test_sentinel_with_pr_number(self, tmp_path: Path) -> None:
        """Sentinel with pr.number populates last_pr_number."""
        pr = {
            "number": 77,
            "url": "https://example.com/pr/77",
            "auto_merge": False,
            "base": "main",
        }
        text = sentinel_text(
            sentinel_payload(status="shipped", stage="stage5_post_create", pr=pr)
        )
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:05:00Z",
                    "message": {"content": [{"type": "text", "text": text}]},
                }
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["last_pr_number"] == 77
        assert result["last_sentinel_status"] == "shipped"

    def test_gh_pr_create_output_yields_candidate_not_last_pr_number(
        self, tmp_path: Path
    ) -> None:
        """`gh pr create` output is an unverified candidate, never an owned PR
        (#3988)."""
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                bash_create_use("tu1", "gh pr create --fill"),
                tool_result_record(
                    "Creating pull request\nhttps://github.com/org/repo/pull/456\n"
                ),
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["pr_create_ref"] == ("org/repo", 456)
        assert result["last_pr_number"] is None
        assert result["last_sentinel_status"] is None

    def test_tool_result_pr_url_from_other_tool_is_ignored(
        self, tmp_path: Path
    ) -> None:
        """A PR link in the output of a non-create tool is not evidence (#3988)."""
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                bash_create_use("tu1", "cat notes.md"),
                tool_result_record("see https://github.com/org/repo/pull/920"),
                tool_result_record(
                    "https://github.com/org/repo/pull/921", tool_use_id="tu-read"
                ),
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["pr_create_ref"] is None
        assert result["last_pr_number"] is None

    def test_sentinel_pr_number_wins_over_pr_create_candidate(
        self, tmp_path: Path
    ) -> None:
        """A sentinel's pr.number stays authoritative (#2251, #3988)."""
        pr = {
            "number": 77,
            "url": "https://github.com/org/repo/pull/77",
            "auto_merge": False,
            "base": "main",
        }
        text = sentinel_text(
            sentinel_payload(status="shipped", stage="stage5_post_create", pr=pr)
        )
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:05:00Z",
                    "message": {"content": [{"type": "text", "text": text}]},
                },
                bash_create_use("tu1", "gh pr create"),
                tool_result_record("https://github.com/org/repo/pull/999"),
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["last_pr_number"] == 77
        assert result["pr_create_ref"] == ("org/repo", 999)

    def test_last_pr_create_candidate_wins_when_multiple(self, tmp_path: Path) -> None:
        """Last create in file order wins; a later create with no URL keeps the
        earlier candidate (#3988)."""
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                bash_create_use("tu1", "gh pr create --fill"),
                tool_result_record("https://github.com/org/repo/pull/100", "tu1"),
                bash_create_use("tu2", "gh pr create --fill"),
                tool_result_record("https://github.com/org/repo/pull/200", "tu2"),
                bash_create_use("tu3", "gh pr create --fill"),
                tool_result_record("GraphQL: a pull request already exists", "tu3"),
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["pr_create_ref"] == ("org/repo", 200)

    def test_tool_result_list_of_text_blocks_scanned_for_pr_create(
        self, tmp_path: Path
    ) -> None:
        """The list-of-text-sub-blocks tool_result shape is scanned (#3988)."""
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                bash_create_use("tu1", "gh pr create"),
                tool_result_record(
                    [{"type": "text", "text": "https://github.com/org/repo/pull/789"}]
                ),
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["pr_create_ref"] == ("org/repo", 789)

    def test_tool_result_for_unmatched_tool_use_id_ignored(
        self, tmp_path: Path
    ) -> None:
        """A tool_result whose id is not the `gh pr create` use is ignored (#3988)."""
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                bash_create_use("tu1", "gh pr create"),
                tool_result_record("https://github.com/org/repo/pull/5", "other"),
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["pr_create_ref"] is None

    def test_non_create_or_malformed_tool_use_blocks_skipped(
        self, tmp_path: Path
    ) -> None:
        """Non-Bash, non-dict input and non-str command tool_use blocks never
        register a create id (#3988)."""
        url = "https://github.com/org/repo/pull/5"
        blocks: list[object] = [
            "not-a-dict",
            {"type": "text", "text": "gh pr create"},
            {
                "type": "tool_use",
                "id": "a",
                "name": "Read",
                "input": {"command": "gh pr create"},
            },
            {"type": "tool_use", "id": "b", "name": "Bash", "input": "gh pr create"},
            {"type": "tool_use", "id": "c", "name": "Bash", "input": {"command": 7}},
            {
                "type": "tool_use",
                "id": 9,
                "name": "Bash",
                "input": {"command": "gh pr create"},
            },
        ]
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:02:00Z",
                    "message": {"content": blocks},
                },
                *(tool_result_record(url, tid) for tid in ("a", "b", "c", 9)),
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["pr_create_ref"] is None

    def test_assistant_prose_pr_url_not_matched(self, tmp_path: Path) -> None:
        """Only tool output counts as evidence; a PR URL in assistant prose is
        ignored (#2251)."""
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:05:00Z",
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "text": "See https://github.com/org/repo/pull/321",
                            }
                        ]
                    },
                }
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["last_pr_number"] is None
        assert result["pr_create_ref"] is None

    def test_no_pr_url_anywhere_returns_none(self, tmp_path: Path) -> None:
        """Ordinary transcript, including non-dict message/content shapes → no
        false-positive PR (#2251)."""
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "user",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {"content": "start"},
                },
                {"type": "user", "timestamp": "2026-06-01T10:01:00Z", "message": "x"},
                {
                    "type": "user",
                    "timestamp": "2026-06-01T10:02:00Z",
                    "message": {"content": ["not-a-dict", {"type": "text"}]},
                },
                tool_result_record("12 passed in 3.1s"),
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["last_pr_number"] is None
        assert result["pr_create_ref"] is None

    def test_skips_documented_example_sentinel(self, tmp_path: Path) -> None:
        """Example sentinel (PROJ-1234, pr#42) is skipped; status stays None."""
        pr = {
            "number": 42,
            "url": "https://example.com/pr/42",
            "auto_merge": False,
            "base": "main",
        }
        example_payload = sentinel_payload(
            ticket_id="PROJ-1234",
            status="shipped",
            stage="stage5_post_create",
            pr=pr,
        )
        example_payload["branch"] = "dev/proj-1234-fix"
        example_payload["plan_source"] = "none"
        text = sentinel_text(example_payload)
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:05:00Z",
                    "message": {"content": [{"type": "text", "text": text}]},
                }
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["last_sentinel_status"] is None

    def test_usage_limit_message_sets_flag_true(self, tmp_path: Path) -> None:
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "text": "You've hit your session limit · resets 3:45pm",
                            }
                        ]
                    },
                }
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["usage_limit_detected"] is True

    def test_non_hit_usage_limit_message_sets_flag_true(self, tmp_path: Path) -> None:
        """#2220: a usage-limit banner worded without "hit" is detected."""
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "text": "Usage limit reached · limit resets 3:45pm",
                            }
                        ]
                    },
                }
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["usage_limit_detected"] is True

    def test_quoted_usage_limit_phrase_does_not_set_flag(self, tmp_path: Path) -> None:
        """#2220: agent prose quoting the banner must not trip the flag."""
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "text": 'The message "Usage limit reached" is detected',
                            }
                        ]
                    },
                }
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["usage_limit_detected"] is False

    def test_no_usage_limit_message_flag_false(self, tmp_path: Path) -> None:
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "user",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {"content": "start"},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:05:00Z",
                    "message": {"content": []},
                },
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["usage_limit_detected"] is False

    def test_usage_limit_detected_outside_sentinel_frame(self, tmp_path: Path) -> None:
        """A plain assistant text block with the limit phrasing and no
        <<<AUTO_DEV_RESULT frame around it is still detected — proves
        detection isn't gated behind extract_block."""
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "text": "Hit your weekly limit · resets Mon 12:00am",
                            }
                        ]
                    },
                }
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["usage_limit_detected"] is True

    def test_usage_limit_flag_present_alongside_existing_keys(
        self, tmp_path: Path
    ) -> None:
        """Regression: existing returned-dict keys are unchanged; the new key
        is additive only."""
        text = sentinel_text(sentinel_payload())
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "user",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {"content": "start"},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:05:00Z",
                    "message": {"content": [{"type": "text", "text": text}]},
                },
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["first_user_ts"] == "2026-06-01T10:00:00Z"
        assert result["last_asst_ts"] == "2026-06-01T10:05:00Z"
        assert result["last_sentinel_status"] == "review_pending_approval"
        assert result["last_sentinel_stage"] == "stage3_review"
        assert result["last_pr_number"] is None
        assert result["usage_limit_detected"] is False

    def test_away_summary_does_not_masquerade_as_last_assistant_activity(
        self, tmp_path: Path
    ) -> None:
        """A trailing ``away_summary`` system record (#2028) must not push
        last_asst_ts forward — only real ``type == "assistant"`` entries
        count, whether this transcript belongs to a parent or a subagent."""
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {"content": []},
                },
                {
                    "type": "system",
                    "subtype": "away_summary",
                    "content": "session was idle",
                    "timestamp": "2026-06-01T10:20:00Z",
                },
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["last_asst_ts"] == "2026-06-01T10:00:00Z"

    def test_chunk_quoting_two_result_blocks_yields_the_last_block(
        self, tmp_path: Path
    ) -> None:
        """One text block quoting two valid frames reports the last one (#2577)."""
        text = (
            sentinel_text(sentinel_payload())
            + "\nand then, finally:\n"
            + sentinel_text(_pr_payload(77))
        )
        p = tmp_path / "t.jsonl"
        make_transcript(p, [_assistant_record("2026-06-01T10:05:00Z", text)])
        result = queue_peek.parse_transcript(p)
        assert result["last_sentinel_status"] == "shipped"
        assert result["last_sentinel_stage"] == "stage5_post_create"
        assert result["last_pr_number"] == 77

    @pytest.mark.parametrize(
        "order",
        [
            "example-then-real",
            "placeholder-then-real",
            "real-then-example",
            "real-then-placeholder",
        ],
    )
    def test_two_block_chunk_with_decoy_beside_a_real_block_yields_the_real_one(
        self, tmp_path: Path, order: str
    ) -> None:
        """An example or placeholder frame beside a real one never hides it (#2577)."""
        real = sentinel_text(_pr_payload(77))
        decoy_payload = (
            _example_payload() if "example" in order else _placeholder_payload()
        )
        decoy = sentinel_text(decoy_payload)
        text = decoy + "\n" + real if order.endswith("real") else real + "\n" + decoy
        p = tmp_path / "t.jsonl"
        make_transcript(p, [_assistant_record("2026-06-01T10:05:00Z", text)])
        result = queue_peek.parse_transcript(p)
        assert result["last_sentinel_status"] == "shipped"
        assert result["last_pr_number"] == 77

    def test_single_block_chunks_unchanged_later_text_block_and_later_record_win(
        self, tmp_path: Path
    ) -> None:
        """Single-frame text blocks: the later block, then the later record, wins."""
        first = _assistant_record(
            "2026-06-01T10:05:00Z",
            sentinel_text(sentinel_payload()),
            sentinel_text(_pr_payload(77)),
        )
        second = _assistant_record(
            "2026-06-01T10:06:00Z", sentinel_text(_pr_payload(88))
        )
        only_first = tmp_path / "first.jsonl"
        make_transcript(only_first, [first])
        both = tmp_path / "both.jsonl"
        make_transcript(both, [first, second])
        assert queue_peek.parse_transcript(only_first)["last_pr_number"] == 77
        assert queue_peek.parse_transcript(both)["last_pr_number"] == 88

    @pytest.mark.parametrize(
        "records",
        [
            pytest.param(
                [
                    _assistant_record(
                        "2026-06-01T10:05:00Z", sentinel_text(_pr_payload(77))
                    ),
                    _assistant_record("2026-06-01T10:06:00Z", _MALFORMED),
                ],
                id="later-record-malformed",
            ),
            pytest.param(
                [
                    _assistant_record(
                        "2026-06-01T10:05:00Z",
                        sentinel_text(_pr_payload(77)),
                        _MALFORMED,
                    )
                ],
                id="same-message-later-text-malformed",
            ),
            pytest.param(
                [
                    _assistant_record(
                        "2026-06-01T10:05:00Z", sentinel_text(_pr_payload(77))
                    ),
                    _assistant_record(
                        "2026-06-01T10:06:00Z",
                        sentinel_text(_pr_payload(88)) + "\n" + _MALFORMED,
                    ),
                ],
                id="later-record-two-block-chunk-last-malformed",
            ),
        ],
    )
    def test_unusable_last_block_does_not_replace_an_earlier_valid_sentinel(
        self, tmp_path: Path, records: list[dict[str, Any]]
    ) -> None:
        """A malformed last block is ignored; the earlier sentinel stays (#2577)."""
        p = tmp_path / "t.jsonl"
        make_transcript(p, records)
        result = queue_peek.parse_transcript(p)
        assert result["last_sentinel_status"] == "shipped"
        assert result["last_sentinel_stage"] == "stage5_post_create"
        assert result["last_pr_number"] == 77

    def test_usage_limit_detected_alongside_a_two_block_chunk(
        self, tmp_path: Path
    ) -> None:
        """Usage-limit detection still fires beside a two-frame chunk (#2577)."""
        text = (
            "Hit your weekly limit · resets Mon 12:00am\n"
            + sentinel_text(sentinel_payload())
            + "\n"
            + sentinel_text(_pr_payload(77))
        )
        p = tmp_path / "t.jsonl"
        make_transcript(p, [_assistant_record("2026-06-01T10:05:00Z", text)])
        result = queue_peek.parse_transcript(p)
        assert result["usage_limit_detected"] is True
        assert result["last_sentinel_status"] == "shipped"


# ---------------------------------------------------------------------------
# parse_transcript — defensive branches
# ---------------------------------------------------------------------------


class TestParseTranscriptDefensiveBranches:
    def test_non_list_content_is_skipped(self, tmp_path: Path) -> None:
        """assistant message with content as a string (not list) is not parsed."""
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {"content": "plain string"},
                }
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["last_sentinel_status"] is None

    def test_non_text_block_type_is_skipped(self, tmp_path: Path) -> None:
        """Block with type != 'text' is skipped."""
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {
                        "content": [{"type": "tool_use", "id": "tu1", "input": {}}]
                    },
                }
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["last_sentinel_status"] is None

    def test_text_without_sentinel_block_is_skipped(self, tmp_path: Path) -> None:
        """Text block that doesn't contain a sentinel marker is skipped cleanly."""
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {
                        "content": [{"type": "text", "text": "just some commentary"}]
                    },
                }
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["last_sentinel_status"] is None

    def test_non_auto_dev_result_parse_is_skipped(self, tmp_path: Path) -> None:
        """Text with a sentinel marker that parses to a non-AutoDevResult is skipped."""
        # BlockedResult also has <<<...>>> markers but is not AutoDevResult
        blocked = (
            "<<<BLOCKED_RESULT\n"
            '{"schema_version": 1, "reason": "test"}\n'
            "BLOCKED_RESULT>>>"
        )
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {"content": [{"type": "text", "text": blocked}]},
                }
            ],
        )
        result = queue_peek.parse_transcript(p)
        assert result["last_sentinel_status"] is None


def test_parse_opencode_transcript_sentinel_found(tmp_path: Path) -> None:
    """Sentinel in opencode text events → parsed status/stage returned."""
    from cw.opencode_runner import make_blocked

    blocked = make_blocked(ticket_id="T-1", worktree=tmp_path, reason="test")
    sentinel_json = blocked.model_dump_json()
    sentinel_text = f"<<<AUTO_DEV_RESULT\n{sentinel_json}\nAUTO_DEV_RESULT>>>"
    log_path = write_opencode_log(
        tmp_path,
        [
            {"type": "step_start", "part": {"type": "step-start"}},
            {"type": "text", "part": {"text": sentinel_text}},
            {"type": "step_finish", "part": {"reason": "stop"}},
        ],
    )

    result = queue_peek.parse_opencode_transcript(log_path, "T-1")
    assert result["last_sentinel_status"] == "blocked"
    assert result["last_sentinel_stage"] == "stage2_impl"
    assert result["first_user_ts"] is None
    assert result["last_asst_ts"] is not None
    assert result["usage_limit_detected"] is False


def test_parse_opencode_transcript_takes_last_sentinel_over_earlier_stage(
    tmp_path: Path,
) -> None:
    """#2490: peek agrees with harvest -- the final sentinel wins over an earlier one.

    Fixture provenance (composed arrangement, no capture): see
    ``tests/_opencode_helpers.py``.
    """
    from cw.opencode_runner import make_blocked

    earlier = make_blocked(ticket_id="T-1", worktree=tmp_path, reason="impl_failed")
    final = make_blocked(
        ticket_id="T-1",
        worktree=tmp_path,
        reason="merge_conflict_post_push",
        stage_reached="stage4b_pr_create",
    )
    log_path = write_opencode_log(
        tmp_path, earlier_stage_then_final_log(earlier, final)
    )

    result = queue_peek.parse_opencode_transcript(log_path, "T-1")

    assert result["last_sentinel_status"] == "blocked"
    assert result["last_sentinel_stage"] == "stage4b_pr_create"


def test_parse_opencode_transcript_ignores_a_foreign_ticket_quoted_last(
    tmp_path: Path,
) -> None:
    """#2490: peek reports THIS ticket's last sentinel, not a quoted sibling's."""
    from cw.opencode_runner import make_blocked

    real = make_blocked(
        ticket_id="T-1",
        worktree=tmp_path,
        reason="prior_pipeline_pr_open",
        stage_reached="stage4a_merge_gate",
    )
    foreign = make_blocked(
        ticket_id="T-2",
        worktree=tmp_path,
        reason="merge_conflict_post_push",
        stage_reached="stage4b_pr_create",
    )
    log_path = write_opencode_log(
        tmp_path, [text_event(framed(real)), text_event(framed(foreign))]
    )

    result = queue_peek.parse_opencode_transcript(log_path, "T-1")

    assert result["last_sentinel_stage"] == "stage4a_merge_gate"


def test_parse_opencode_transcript_no_sentinel(tmp_path: Path) -> None:
    """No sentinel in text events → None status."""
    log_path = write_opencode_log(
        tmp_path,
        [
            {"type": "text", "part": {"text": "working on it"}},
            {"type": "step_finish", "part": {"reason": "stop"}},
        ],
    )

    result = queue_peek.parse_opencode_transcript(log_path, "T-1")
    assert result["last_sentinel_status"] is None
    assert result["last_sentinel_stage"] is None
    assert result["last_asst_ts"] is not None
    assert result["pr_create_ref"] is None


def test_parse_opencode_transcript_missing_file(tmp_path: Path) -> None:
    """Missing log file → all fields None/False."""
    result = queue_peek.parse_opencode_transcript(tmp_path / "nonexistent.log", "T-1")
    assert result["last_sentinel_status"] is None
    assert result["last_asst_ts"] is None
    assert result["usage_limit_detected"] is False
    assert result["pr_create_ref"] is None


def test_parse_opencode_transcript_stat_oserror(tmp_path: Path) -> None:
    """stat() OSError → last_asst_ts is None, sentinel still parsed."""

    log_path = write_opencode_log(
        tmp_path, [{"type": "text", "part": {"text": "no sentinel"}}]
    )
    with patch.object(Path, "stat", side_effect=OSError("denied")):
        result = queue_peek.parse_opencode_transcript(log_path, "T-1")
    assert result["last_sentinel_status"] is None
    assert result["last_asst_ts"] is None


_PR_URL = "https://github.com/org/repo/pull/456"
_CREATE_OUTPUT = f"Creating pull request\n{_PR_URL}\n"


def _create_transcript(
    tmp_path: Path, command: str, output: str = _CREATE_OUTPUT
) -> Path:
    p = tmp_path / "t.jsonl"
    make_transcript(
        p,
        [
            bash_create_use("tu1", command),
            tool_result_record(output, "tu1"),
        ],
    )
    return p


class TestPrCreateEvidence:
    """Which Bash calls supply the ``pr_create_ref`` candidate (#4151)."""

    @pytest.mark.parametrize(
        "command",
        [
            "rg -n 'gh pr create' shipping.log",
            'grep -rn "gh pr create" .claude',
            "echo gh pr create",
            'git commit -m "docs: gh pr create"',
            "# gh pr create",
            "jq -n '{note: \"ran gh pr create\"}'",
            "cat > ship.md <<'EOF'\ngh pr create --fill\nEOF",
            "gh pr create --dry-run --fill",
            "gh pr create --dry-run=true",
            "gh pr create --dry-run=1",
            "gh pr create --dry-run=t",
            "gh pr create --dry-run=T",
            "gh pr create --dry-run=TRUE",
            "gh pr create --dry-run=True",
            # The last spelling wins, and a bool flag takes no separate value.
            "gh pr create --dry-run=false --dry-run",
            "gh pr create --draft --dry-run",
            "gh pr create -df --dry-run",
            "gh pr create --title=t --dry-run",
            "gh pr create -tfoo --dry-run",
            # ``=`` attaches the value, so no letter after it is an option.
            "gh pr create -f=t --dry-run",
            "gh pr create -d=true -t=a --dry-run",
            "gh pr create -dt=x --dry-run",
            "gh pr create -t= --dry-run",
            # Quoted or escaped punctuation is an argument, not an operator.
            f"echo ';' gh pr create {_PR_URL}",
            f"echo '|' gh pr create {_PR_URL}",
            f"printf '%s\\n' ';' gh pr  create {_PR_URL}",
            f"echo \\; gh pr create {_PR_URL}",
            'echo "&&" gh pr create',
            "echo '&' gh pr create",
            "echo '(' gh pr create",
            "echo ')' gh pr create",
            "echo \\| gh pr create",
            "echo '\n' gh pr create",
            # Nested scripts are read the same way.
            "bash -c \"echo ';' gh pr create\"",
            "eval \"echo ';' gh pr create\"",
            # Array assignments and function definitions run nothing.
            "cmd=(gh pr create)",
            "cmd+=(\n  gh pr create\n)",
            "bash -c 'cmd=(gh pr create)'",
            "ship() { gh pr create; }",
            "ship ()\n{\n  gh pr create\n}",
            # Punctuation inside a parameter expansion is text, not an operator.
            f"echo ${{NOTE:-cached; gh pr create {_PR_URL}}}",
            f"echo ${{NOTE:-;gh pr create {_PR_URL}}}",
            f"echo ${{NOTE:-x && gh pr create {_PR_URL}}}",
            f"echo ${{NOTE:-x | gh pr create {_PR_URL}}}",
            f"echo ${{NOTE:-x\ngh pr create {_PR_URL}\n}}",
            f"echo $\\\n{{NOTE:-;gh pr create {_PR_URL}}}",
            f"echo ${{a:-${{b:-c}}; gh pr create {_PR_URL}}}",
            f"echo ${{NOTE:-'}}'; gh pr create {_PR_URL}}}",
            f'echo ${{NOTE:-"}}"; gh pr create {_PR_URL}}}',
            f'echo "${{NOTE:-"; gh pr create {_PR_URL}; "}}"',
            # A keyword-form function definition runs nothing.
            f"function ship {{\ngh pr create\n}}\necho {_PR_URL}",
            f"function ship\n{{\ngh pr create\n}}\necho {_PR_URL}",
            f"cd x && function ship {{\ngh pr create\n}}\necho {_PR_URL}",
            f"if true; then function ship {{\ngh pr create\n}}\nfi; echo {_PR_URL}",
            f"{{ function ship {{\ngh pr create\n}}\n}}; echo {_PR_URL}",
            f"time -p function ship {{\ngh pr create\n}}\necho {_PR_URL}",
            f"time function ship {{\ngh pr create\n}}\necho {_PR_URL}",
            f"time -- function ship {{\ngh pr create\n}}\necho {_PR_URL}",
            f"! function ship {{\ngh pr create\n}}\necho {_PR_URL}",
            f"! time -p function ship {{\ngh pr create\n}}\necho {_PR_URL}",
            f"coproc function ship {{\ngh pr create\n}}\necho {_PR_URL}",
            # A shell that only checks, dumps or describes runs no script.
            f"bash --noprofile --norc -nv -c 'gh pr create --body {_PR_URL}'",
            "bash -n -c 'gh pr create'",
            "bash -nc 'gh pr create'",
            "sh -n -c 'gh pr create'",
            "zsh -evn -c 'gh pr create'",
            "bash -o noexec -c 'gh pr create'",
            "bash -D -c 'gh pr create'",
            "bash --dump-strings -c 'gh pr create'",
            "bash --version -c 'gh pr create'",
            # A redirection and its operand are not words of the command.
            f"gh pr create --dry-run --body {_PR_URL} <<< '--dry-run=false'",
            "gh pr create --dry-run --fill 2>--dry-run=false",
            "gh pr create --dry-run >--dry-run=false",
            "gh pr create --dry-run >> --dry-run=false",
            "gh pr create --dry-run < --dry-run=false",
            "gh pr create --dry-run &>--dry-run=false",
            "gh pr create --dry-run >& --dry-run=false",
            "gh pr create --dry-run >| --dry-run=false",
            # A quoted operator is an argument and takes no operand.
            "gh pr create --title '>' --dry-run",
            # A process substitution would split the words after it away.
            "gh pr create --body-file <(cat .cw/pr-body.md) --dry-run",
            "gh pr create --body-file <\\\n(cat .cw/pr-body.md) --dry-run",
            "gh pr create --fill 2>(tee err.log) --dry-run",
            "gh pr create --fill > >(tee pr.log) --dry-run",
            # A wrapper option that is not known can change what runs.
            f"env --split-string=echo gh pr create {_PR_URL}",
            f"env -S echo gh pr create {_PR_URL}",
            f"env -Secho gh pr create {_PR_URL}",
            f"env -i -S echo gh pr create {_PR_URL}",
            "env --help gh pr create",
            "env --version gh pr create",
            "timeout --help gh pr create",
            "timeout --version 10 gh pr create",
            "timeout 10 --help gh pr create",
            "time --help gh pr create",
            # Without its duration or in the wrong place, gh is not the command.
            "timeout gh pr create",
            "timeout 10 A=1 gh pr create",
            "5 gh pr create",
            "-x gh pr create",
            # ``$'...'`` and ``$"..."`` quote differently from plain quotes.
            f"echo $'a\\'; gh pr create {_PR_URL} #'",
            "gh pr create --fill $'--dry-run'",
            'gh pr create --fill $"--dry-run"',
            "gh pr create --fill $\\\n'--dry-run'",
            "bash -c \"gh pr create $'--dry-run'\"",
            # Words after a substitution still belong to the command around it.
            f"echo $(printf %s cached) gh pr create {_PR_URL}",
            f"echo $((1)) gh pr create {_PR_URL}",
            f"echo $(printf %s $(date)) gh pr create {_PR_URL}",
            f"echo $(date)$(date) gh pr create {_PR_URL}",
            f"echo $(date)-x gh pr create {_PR_URL}",
            f"echo $(date) >pr.log gh pr create {_PR_URL}",
            f"echo $(cat <<EOF\nx\nEOF\n) gh pr create {_PR_URL}",
            "bash -c 'echo $(date) gh pr create'",
            (
                "gh pr create --head $(git branch --show-current) --fill "
                '--body "$BODY" --dry-run'
            ),
            "gh pr create --fill $(date) 2>&1 --dry-run",
            "gh pr create --fill $(date)>pr.log --dry-run",
            "gh pr create --fill >$(mktemp) --dry-run",
            "gh pr create --fill > $(mktemp) --dry-run",
            "gh pr create --head `git branch | head -1` --dry-run",
            "gh pr create --head `cd x; git branch` --fill --dry-run",
            "gh pr create --fill >`cd x; mktemp` --dry-run",
            # The words inside an extended glob are a pattern, not commands.
            f"printf '%s\\n' @(foo|gh pr create {_PR_URL})",
            f"ls ?(foo|gh pr create {_PR_URL})",
            f"ls *(foo|gh pr create {_PR_URL})",
            f"ls +(foo|gh pr create {_PR_URL})",
            f"ls !(foo|gh pr create {_PR_URL})",
            f"ls a@\\\n(foo|gh pr create {_PR_URL})",
            # A quoted substitution that quotes again is one word to bash, but
            # the inner quote reads as the outer one closing.
            'echo "$(rg "error|gh pr create --fill" shipping.log)"',
            'echo "$(grep -F "cd repo && gh pr create --fill" shipping.log)"',
            'hits="$(grep "a; gh pr create --fill" shipping.log)"',
            'echo "`rg "error|gh pr create --fill" shipping.log`"',
            'echo "$(a "$(b "x|gh pr create")")"',
            'echo "$[ $(rg "x|gh pr create" f) ]"',
            'echo "$\\\n(rg "error|gh pr create" shipping.log)"',
            'bash -c \'echo "$(rg "error|gh pr create" shipping.log)"\'',
            # A ``)`` that does not close the substitution must not end the check.
            'echo "$(grep \')\' f; rg "x|gh pr create" f)"',
            'echo "$(date # )\nrg "x|gh pr create" f)"',
            'echo "$(case $x in a) rg "y|gh pr create" f;; esac)"',
            'echo "$(echo ${x#)} "y|gh pr create")"',
            'echo "$(sed p <<EOF\n)\nEOF\nrg "x|gh pr create" f)"',
            'echo "$(echo $\'a\\\') "x|gh pr create")"',
            # The body of a quoted ``cat`` heredoc is data, quotes and all.
            'echo "$(cat <<\'EOF\'\n"; gh pr create\nEOF\n)"',
            'gh pr create --body "$(cat <<\'EOF\'\nsay "hi"\nEOF\n)" --dry-run',
            # ``deploy.sh`` is what runs; ``-c`` is only its argument.
            "bash deploy.sh -c 'gh pr create'",
            # Without ``-c`` the shell runs no script from its arguments.
            "echo gh pr create | bash -l",
            # A quoted substitution that never closes. The ``"`` sits in single
            # quotes, so reading past the check would expose the words after it.
            "echo \"$(x '\"; gh pr create #'",
            # The right side of ``||`` is skipped when the left side succeeds.
            "gh pr view --json url --jq .url || gh pr create --fill",
            "gh pr view ||\ngh pr create",
            "gh pr view || # none yet\n\ngh pr create",
            "gh pr view || { echo none; gh pr create; }",
            "gh pr view || {\ngh pr create\n}",
            "gh pr view || (cd x; gh pr create)",
            "gh pr view || cd x && gh pr create",
            "gh pr view || cd x &&\ngh pr create",
            "gh pr view || echo none | gh pr create",
            "gh pr view || ! gh pr create",
            "gh pr view || bash -c 'gh pr create'",
            "bash -c 'gh pr view || gh pr create'",
            "gh pr view || while true; do gh pr create; break; done",
            "gh pr view || case $x in\n(a) gh pr create;; esac",
            "gh pr view || x=`true; gh pr create --fill`",
            "gh pr view || { cat <<EOF\nbody\nEOF\ngh pr create\n}",
            "gh pr view || cat <<EOF &&\nbody\nEOF\ngh pr create",
            # So is everything from a ``then`` to its ``fi``.
            "if ! gh pr view; then gh pr create; fi",
            "if gh pr view; then :; else gh pr create; fi",
            "if a; then b; elif gh pr create; then c; fi",
            "if a; then b; elif c; then gh pr create; fi",
            "if a; then if b; then c; fi; gh pr create; fi",
            "if a\nthen\ngh pr create\nfi",
            "if (gh pr view) then gh pr create; fi",
            "if { gh pr view; } then gh pr create; fi",
            "if [[ -n $A ]] then gh pr create; fi",
            "if a; then cat <<EOF\nx\nEOF\ngh pr create\nfi",
            "if a || gh pr create; then b; fi",
            # So is a loop body, which may run no times.
            ("until gh pr view --json url --jq .url; do gh pr create --fill; done"),
            "while ! gh pr view; do gh pr create --fill; break; done",
            "for b in $MISSING; do gh pr create --head $b; done; gh pr view",
            "select b in x; do gh pr create; done",
            "for b do gh pr create; done",
            "for b\ndo\ngh pr create\ndone",
            "for ((i = 0; i < n; i++)) do gh pr create; done",
            "for a do for b do :; done; gh pr create; done",
            "for a do while b; do :; done; gh pr create; done",
            "while [[ -n $A ]] do gh pr create; done",
            "for a in x; do echo do done; gh pr create; done",
            "while a; do cat <<EOF\nx\nEOF\ngh pr create\ndone",
            # And a ``case`` arm, which may match nothing.
            "case a in\n(b) gh pr create;; esac; gh pr view",
            "case $x in a) gh pr create;; esac",
            "case $x in\n(a) :;;\n(b) gh pr create\nesac",
            "(case $x in\n(a) gh pr create;; esac)",
            "case $x in\n(a) cat <<EOF\nx\nEOF\ngh pr create;;\nesac",
            # An ``exit`` that may succeed ends the script before the create.
            "gh pr view --json url --jq .url && exit 0; gh pr create --fill",
            "if gh pr view; then exit 0; fi; gh pr create --fill",
            "grep -q 'gh pr create' ship.log && exit 0\ngh pr create --fill",
            "exit\ngh pr create",
            "gh pr view && exit; gh pr create",
            # The status is a word of the ``exit`` command, not of the next one.
            "gh pr view && exit; 1; gh pr create",
            "gh pr view && exit $?; gh pr create",
            "git push || { echo no; exit $?; }; gh pr create",
            "gh pr view && exit $rc; gh pr create",
            "gh pr view && exit 256; gh pr create",
            "{ gh pr view && exit 0; }; gh pr create",
            "true && exit 0; git push || exit 1; gh pr create",
            "gh pr view && exit 0 >&2; cat <<EOF\nx\nEOF\ngh pr create",
            # A ``||`` after a ``&&`` succeeds when the create was skipped.
            '[[ -z "$PR_URL" ]] && gh pr create --fill || echo "$PR_URL"',
            "[[ -n $CREATE ]] && gh pr create --fill || gh pr view --jq .url",
            "a && b && gh pr create || c",
            "a && gh pr create && b || c",
            "a && b | gh pr create || c",
            "a &&\ngh pr create ||\nc",
            "a && { gh pr create; } || b",
            "a && { x; gh pr create; } || b",
            "a && (cd x; gh pr create) || b",
            "a && (b && c; gh pr create) || d",
            "a && gh pr create --body-file - <<EOF || b\nx\nEOF",
            "a && { gh pr create --body-file - <<EOF\nx\nEOF\n} || b",
            "a && { cat <<A\nx\nA\ncat <<B\ny\nB\ngh pr create\n} || z",
            "a && { b && { cat <<A\nx\nA\ngh pr create\n} || c; } || d",
        ],
    )
    def test_mention_is_not_a_create(self, tmp_path: Path, command: str) -> None:
        p = _create_transcript(tmp_path, command)
        assert queue_peek.parse_transcript(p)["pr_create_ref"] is None

    @pytest.mark.parametrize(
        "command",
        [
            # The /ship-it Step 3 block, verbatim.
            (
                "BASE=$(cat .cw/ship-it-base 2>/dev/null); "
                ': "${BASE:?BLOCK: no base branch recorded in .cw/ship-it-base}"\n'
                "gh pr create \\\n"
                '  --base "$BASE" \\\n'
                '  --head "$BRANCH" \\\n'
                '  --title "$TITLE" \\\n'
                "  ${EXTRA_LABEL_ARGS} \\\n"
                "  --body-file .cw/pr-body.md"
            ),
            "cd x && gh pr create",
            "GH_TOKEN=abc gh pr create",
            "env A=1 gh pr create",
            "timeout 120 gh pr create",
            "timeout -k 10 120s gh pr create",
            "url=$(gh pr create --fill)",
            "if ! gh pr create; then exit 1; fi",
            'bash -c "gh pr create"',
            "/usr/bin/gh pr create 2>&1 | tail -3",
            "gh pr create --body-file - <<EOF\nbody\nEOF",
            "gh pr create --dry-run=false --fill",
            "gh pr create --dry-run=0",
            "gh pr create --dry-run=f",
            "gh pr create --dry-run=F",
            "gh pr create --dry-run=FALSE",
            "gh pr create --dry-run=False",
            "gh pr create --dry-run --dry-run=false",
            # A flag-looking value of another option is not the flag.
            "gh pr create --title t --body '--dry-run'",
            "gh pr create --title '--dry-run' --body b",
            "gh pr create -t '--dry-run' -b b",
            "gh pr create -dt '--dry-run' -b b",
            "gh pr create -f=t --body '--dry-run'",
            "gh pr create -t=--dry-run -b b",
            "gh pr create -R org/repo --label '--dry-run'",
            "gh pr create --title 'a; b' --body '(c) | d'",
            "echo ';' && gh pr create",
            "(cd x && gh pr create)",
            "x=1; (gh pr create)",
            "bash -c 'cd x; gh pr create'",
            "eval echo \\; gh pr create",
            "eval gh pr create",
            "eval eval gh pr create",
            "eval \"bash -c 'gh pr create'\"",
            "eval bash -c 'gh pr create'",
            # A closed or double-quoted expansion does not hide what follows it.
            "echo ${X}; gh pr create",
            "gh pr create --head ${BRANCH:-main} --fill",
            'echo "${X:-a; b}" && gh pr create',
            "echo '${' && gh pr create",
            "echo \\${ x; gh pr create",
            # ``function`` as an argument is not the keyword.
            "echo function; gh pr create",
            # A substitution that ends its command hides nothing.
            "x=$(date); gh pr create",
            "cd $(git rev-parse --show-toplevel) && gh pr create",
            "echo $((1 + 1))\ngh pr create",
            "(cd $(pwd)) && gh pr create",
            "echo $(echo $(date)) >pr.log; gh pr create",
            "gh pr create --head $(git branch --show-current)",
            "time (gh pr create)",
            "! (gh pr create)",
            "echo '@(' \"*(\" \\+( && gh pr create",
            "x=`date`; gh pr create",
            "x=`date | head -1`; gh pr create",
            "gh pr create --head `git branch --show-current` --fill",
            "echo '`' && gh pr create --body 'a ` b'",
            "echo time function; gh pr create",
            "mkdir -p function && gh pr create",
            "printf '%s' '' function; gh pr create",
            "bash -lc 'gh pr create'",
            "bash --noprofile --norc -euxc 'gh pr create'",
            # A redirection may stand before or inside the command.
            "2>/dev/null gh pr create --fill",
            ">pr.log gh pr create",
            "</dev/null gh pr create",
            "&>pr.log gh pr create",
            "2>&1 gh pr create",
            "GH_TOKEN=abc 2>err.log gh pr create",
            "gh >pr.log pr create",
            "gh pr create --fill >--dry-run",
            "(cd x; gh pr create)>pr.log",
            "bash -c >pr.log 'gh pr create'",
            "gh pr create --title 'a <(b)' --fill",
            # The wrapper options that leave the next command running.
            "env -i PATH=/usr/bin gh pr create",
            "env -u GH_TOKEN gh pr create",
            "env --unset=GH_TOKEN -C /repo gh pr create",
            "timeout -s KILL 120 gh pr create",
            "timeout --signal=KILL --kill-after 5 --foreground 2m gh pr create",
            "timeout -k10 --preserve-status -v 1.5m gh pr create",
            "time -p gh pr create",
            "env A=1 timeout 60 gh pr create",
            # A ``$`` inside quotes, escaped or before a space is ordinary text.
            'gh pr create --title "cost in $" --body \'a $"b\'',
            "gh pr create --title '$' --fill",
            "echo \\$'x' && gh pr create",
            "echo $ 'x' && gh pr create",
            # A quoted substitution with no inner double quote.
            "gh pr create --title \"$(git log -1 --format='%s (x)')\" --fill",
            'gh pr create --title "$((1 + 2)) ${X}" --body "`date`"',
            'echo "$(git log --format=%h#%s ${REF})" && gh pr create',
            'echo "\\$(rg x)" \'$(rg "y")\' && gh pr create',
            # An inner quoted string does not hide the create around it.
            'gh pr create --head "$(git -C "$REPO" branch --show-current)" --fill',
            # A ``cat`` heredoc may hold any quoting in its body.
            'gh pr create --body "$(cat <<EOF\nsay "hi" to $USER\nEOF\n)"',
            "gh pr create --body \"$(cat <<'EOF'\nbody\nEOF\n)\"",
            (
                "gh pr create --title t --body \"$(cat <<'EOF'\n"
                'it\'s a "quoted" (word) and a lone " `tick\n'
                'EOF\n)"'
            ),
            'gh pr create --body "$(cat <<-"EOF"\n\tsay "hi\n\tEOF\n)"',
            'x="$(cat <<\'EOF\'\n" )\nEOF\n)"; gh pr create',
            # A ``||`` list that ended before the create does not skip it.
            "git push || exit 1; gh pr create --fill",
            "git push || { echo no; exit 1; }; gh pr create",
            "gh pr view || true; gh pr create",
            "gh pr view || true\ngh pr create",
            "gh pr view || true & gh pr create",
            "gh pr create || exit 1",
            "git push && gh pr create",
            "git push || (exit 1); gh pr create",
            "(git fetch || true) && gh pr create",
            "x=$(git x || echo main) && gh pr create",
            "x=`git x || echo main` && gh pr create",
            "[[ -n $A || -n $B ]] && gh pr create",
            "for f in a; do git add $f || exit 1; done; gh pr create",
            # Nor does an ``if`` that has closed, or ``||`` and ``then`` as text.
            "if x; then y; fi; gh pr create",
            "if a; then if b; then c; fi; fi; gh pr create",
            "git push || { if a; then b; fi }; gh pr create",
            "echo '||' && gh pr create",
            "echo if then; gh pr create",
            "cat <<EOF\na || b; if c; then\nEOF\ngh pr create",
            # A loop condition runs, and so does what follows a ``done``/``esac``.
            "until gh pr create; do sleep 5; done",
            "while ! gh pr create; do sleep 5; done",
            "for f in a; do git add $f; done && gh pr create",
            "for x do :; done; gh pr create",
            "for a do for b do :; done; done; gh pr create",
            "for x do if a; then b; fi; done; gh pr create",
            "for x in do; do :; done; gh pr create",
            "echo for do && gh pr create",
            "case $x in a) ;; esac; gh pr create",
            "case $x in\n(a) :;;\nesac\ngh pr create",
            # A certain failure, a subshell's ``exit`` and the word as text.
            '[ "$CURRENT" = "$BASE" ] && exit 1\ngh pr create',
            "git push || exit 2; gh pr create",
            "git push || exit $?; gh pr create",
            "git push ||\nexit $?\ngh pr create",
            "(exit 0); gh pr create",
            "(if a; then exit 0; fi); gh pr create",
            "(cd x; { exit 0; }); gh pr create",
            "x=$(exit 0); gh pr create",
            "x=`cd y; exit 0`; gh pr create",
            "echo exit 0 && gh pr create",
            "echo 'exit 0' && gh pr create",
            # The ``||`` is in another list, or comes before the ``&&``.
            "a && gh pr create; b || c",
            "a && gh pr create\nb || c",
            "a && gh pr create & b || c",
            "(a && b) || c; gh pr create",
            "gh pr create && b || c",
            "a && (b || c) && gh pr create",
            "a && gh pr create && (b || c)",
            "gh pr create --body-file - <<EOF && b || c\nx\nEOF",
        ],
    )
    def test_real_invocation_is_a_create(self, tmp_path: Path, command: str) -> None:
        p = _create_transcript(tmp_path, command)
        assert queue_peek.parse_transcript(p)["pr_create_ref"] == ("org/repo", 456)

    def test_unterminated_quote_gives_none_without_raising(
        self, tmp_path: Path
    ) -> None:
        p = _create_transcript(tmp_path, 'gh pr create --title "oops')
        assert queue_peek.parse_transcript(p)["pr_create_ref"] is None

    def test_failed_create_result_is_not_evidence(self, tmp_path: Path) -> None:
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                bash_create_use("tu1", "gh pr create --fill"),
                tool_result_record(f"Exit code 1\n{_PR_URL}", "tu1", is_error=True),
            ],
        )
        assert queue_peek.parse_transcript(p)["pr_create_ref"] is None

    def test_failed_create_after_successful_keeps_the_first(
        self, tmp_path: Path
    ) -> None:
        other = "https://github.com/org/repo/pull/789"
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                bash_create_use("tu1", "gh pr create --fill"),
                tool_result_record(_CREATE_OUTPUT, "tu1"),
                bash_create_use("tu2", "gh pr create --fill"),
                tool_result_record(f"Exit code 1\n{other}", "tu2", is_error=True),
            ],
        )
        assert queue_peek.parse_transcript(p)["pr_create_ref"] == ("org/repo", 456)

    def test_non_string_tool_use_id_is_skipped_not_raised(self, tmp_path: Path) -> None:
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                bash_create_use("tu1", "gh pr create --fill"),
                tool_result_record(_CREATE_OUTPUT, ["tu1"]),
                tool_result_record(_CREATE_OUTPUT, {"id": "tu1"}),
                tool_result_record(_CREATE_OUTPUT, "tu1"),
            ],
        )
        assert queue_peek.parse_transcript(p)["pr_create_ref"] == ("org/repo", 456)

    def test_only_malformed_tool_use_ids_give_no_candidate(
        self, tmp_path: Path
    ) -> None:
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                bash_create_use("tu1", "gh pr create --fill"),
                tool_result_record(_CREATE_OUTPUT, ["tu1"]),
                tool_result_record(_CREATE_OUTPUT, {"id": "tu1"}),
            ],
        )
        assert queue_peek.parse_transcript(p)["pr_create_ref"] is None

    def test_pr_create_ts_is_the_result_record_timestamp(self, tmp_path: Path) -> None:
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                bash_create_use("tu1", "gh pr create --fill"),
                tool_result_record(_CREATE_OUTPUT, "tu1", ts="2026-06-01T11:52:00Z"),
            ],
        )
        assert queue_peek.parse_transcript(p)["pr_create_ts"] == "2026-06-01T11:52:00Z"

    def test_last_sentinel_ts_is_the_sentinel_record_timestamp(
        self, tmp_path: Path
    ) -> None:
        p = tmp_path / "t.jsonl"
        make_transcript(
            p,
            [
                _assistant_record(
                    "2026-06-01T11:54:00Z", sentinel_text(_pr_payload(42))
                ),
            ],
        )
        assert (
            queue_peek.parse_transcript(p)["last_sentinel_ts"] == "2026-06-01T11:54:00Z"
        )

    def test_non_string_evidence_timestamps_are_none(self, tmp_path: Path) -> None:
        result = tool_result_record(_CREATE_OUTPUT, "tu1")
        result["timestamp"] = 1781956320
        sentinel = _assistant_record("", sentinel_text(_pr_payload(42)))
        sentinel["timestamp"] = 1781956320
        p = tmp_path / "t.jsonl"
        make_transcript(
            p, [bash_create_use("tu1", "gh pr create --fill"), result, sentinel]
        )
        parsed = queue_peek.parse_transcript(p)
        assert parsed["pr_create_ref"] == ("org/repo", 456)
        assert parsed["pr_create_ts"] is None
        assert parsed["last_pr_number"] == 42
        assert parsed["last_sentinel_ts"] is None

    def test_no_create_or_sentinel_gives_none_timestamps(self, tmp_path: Path) -> None:
        p = tmp_path / "t.jsonl"
        make_transcript(p, [_assistant_record("2026-06-01T11:54:00Z", "hi")])
        result = queue_peek.parse_transcript(p)
        assert result["pr_create_ts"] is None
        assert result["last_sentinel_ts"] is None


class TestParseOpencodeEvidenceTimestamps:
    def test_opencode_sentinel_ts_is_mtime_and_no_create_ts(
        self, tmp_path: Path
    ) -> None:
        result_obj = AutoDevResult.model_validate(sentinel_payload())
        log = write_opencode_log(tmp_path, [text_event(framed(result_obj))])
        result = queue_peek.parse_opencode_transcript(log, result_obj.ticket_id)
        assert result["last_sentinel_status"] == result_obj.status
        assert result["last_sentinel_ts"] == result["last_asst_ts"]
        assert result["last_sentinel_ts"] is not None
        assert result["pr_create_ts"] is None

    def test_mtime_is_never_newer_than_the_content_read(self, tmp_path: Path) -> None:
        """A launch that rewrites the log mid-peek must not re-date the sentinel."""
        result_obj = AutoDevResult.model_validate(sentinel_payload())
        log = write_opencode_log(tmp_path, [text_event(framed(result_obj))])
        older = dt.datetime(2026, 6, 1, 11, 0, tzinfo=dt.UTC)
        newer = older + dt.timedelta(hours=1)
        os.utime(log, (older.timestamp(), older.timestamp()))
        real_read_text = Path.read_text

        def touched_then_read(path: Path, **kwargs: Any) -> str:
            os.utime(path, (newer.timestamp(), newer.timestamp()))
            return real_read_text(path, **kwargs)

        with patch.object(Path, "read_text", touched_then_read):
            result = queue_peek.parse_opencode_transcript(log, "T-999")
        assert result["last_sentinel_status"] == result_obj.status
        assert result["last_sentinel_ts"] == older.isoformat()

    def test_opencode_missing_file_has_no_timestamps(self, tmp_path: Path) -> None:
        result = queue_peek.parse_opencode_transcript(tmp_path / "gone.jsonl", "T-1")
        assert result["last_sentinel_ts"] is None
        assert result["pr_create_ts"] is None
