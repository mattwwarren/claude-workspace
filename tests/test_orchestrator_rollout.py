"""Tests for cw.orchestrator_rollout -- the codex rollout reader (#4244)."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from cw.orchestrator_rollout import (
    UNKNOWN_ORCHESTRATOR,
    OrchestratorSummary,
    read_orchestrator_rollout,
)
from cw.usage_flow import FlowTokens
from tests._shared.flow_builders import (
    BEFORE_WINDOW,
    IN_WINDOW,
    WINDOW_END,
    WINDOW_START,
    rollout_ask,
    rollout_meta,
    rollout_reply,
    rollout_tokens,
    rollout_user,
    write_rollout,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def _read(path: Path) -> OrchestratorSummary:
    return read_orchestrator_rollout(path, since=WINDOW_START, until=WINDOW_END)


def _nested(record: dict[str, object], *keys: str) -> dict[str, object]:
    for key in keys:
        child = record[key]
        assert isinstance(child, dict)
        record = child
    return record


def _tokens_without_cached() -> dict[str, object]:
    record = rollout_tokens(IN_WINDOW, inp=50, cached=20, out=5)
    del _nested(record, "payload", "info", "total_token_usage")["cached_input_tokens"]
    return record


def _total_usage_is_a_list() -> dict[str, object]:
    record = rollout_tokens(IN_WINDOW, inp=50, cached=20, out=5)
    _nested(record, "payload", "info")["total_token_usage"] = [50, 20, 5]
    return record


def _user_message_without_id() -> dict[str, object]:
    record = rollout_user(IN_WINDOW, "u1", "text")
    del _nested(record, "payload", "item")["id"]
    return record


def _content_is_a_string() -> dict[str, object]:
    record = rollout_user(IN_WINDOW, "u1", "text")
    _nested(record, "payload", "item")["content"] = "text"
    return record


def _timestamp_is_an_int() -> dict[str, object]:
    record = rollout_user(IN_WINDOW, "u1", "text")
    record["timestamp"] = 1
    return record


class TestTokens:
    def test_delta_from_the_last_pre_window_sample(self, tmp_path: Path) -> None:
        path = write_rollout(
            tmp_path / "r.jsonl",
            [
                rollout_meta(),
                rollout_tokens(BEFORE_WINDOW, inp=100, cached=40, out=10),
                rollout_tokens(IN_WINDOW, inp=300, cached=100, out=30),
                rollout_tokens(
                    IN_WINDOW + timedelta(minutes=5), inp=500, cached=200, out=50
                ),
                rollout_tokens(WINDOW_END, inp=900, cached=300, out=90),
            ],
        )

        summary = _read(path)

        # input 400, cached 160, so uncached 240; output 40.
        assert summary.tokens == FlowTokens(
            uncached_input_tokens=240, output_tokens=40, cached_input_tokens=160
        )

    def test_without_a_pre_window_sample_counts_from_zero(self, tmp_path: Path) -> None:
        path = write_rollout(
            tmp_path / "r.jsonl",
            [rollout_meta(), rollout_tokens(IN_WINDOW, inp=50, cached=20, out=5)],
        )

        assert _read(path).tokens == FlowTokens(
            uncached_input_tokens=30, output_tokens=5, cached_input_tokens=20
        )

    def test_no_in_window_sample_is_unknown(self, tmp_path: Path) -> None:
        path = write_rollout(
            tmp_path / "r.jsonl",
            [rollout_meta(), rollout_tokens(BEFORE_WINDOW, inp=50, cached=20, out=5)],
        )

        assert _read(path).tokens is None

    def test_sample_with_null_info_is_skipped(self, tmp_path: Path) -> None:
        empty = rollout_tokens(IN_WINDOW + timedelta(minutes=1), inp=0, cached=0, out=0)
        payload = empty["payload"]
        assert isinstance(payload, dict)
        payload["info"] = None
        path = write_rollout(
            tmp_path / "r.jsonl",
            [
                rollout_meta(),
                rollout_tokens(IN_WINDOW, inp=50, cached=20, out=5),
                empty,
            ],
        )

        assert _read(path).tokens == FlowTokens(
            uncached_input_tokens=30, output_tokens=5, cached_input_tokens=20
        )


class TestMessages:
    def test_replies_typed_kickoff_and_asks(self, tmp_path: Path) -> None:
        path = write_rollout(
            tmp_path / "r.jsonl",
            [
                rollout_meta(),
                rollout_user(BEFORE_WINDOW, "u0", "typed before the window"),
                rollout_reply(BEFORE_WINDOW, "u1"),
                rollout_ask(BEFORE_WINDOW),
                rollout_user(IN_WINDOW, "u2", "kickoff text"),
                rollout_ask(IN_WINDOW + timedelta(minutes=1)),
                rollout_reply(IN_WINDOW + timedelta(minutes=2), "u3"),
                rollout_reply(IN_WINDOW + timedelta(minutes=2), "u3"),
                rollout_user(IN_WINDOW + timedelta(minutes=3), "u4", "follow-up"),
                rollout_user(
                    IN_WINDOW + timedelta(minutes=4),
                    "u5",
                    "<turn_aborted>injected</turn_aborted>",
                ),
                rollout_ask(IN_WINDOW + timedelta(minutes=5), name="wait"),
                rollout_reply(WINDOW_END, "u6"),
            ],
        )

        summary = _read(path)

        assert summary.question_replies == 1
        assert summary.typed_messages == 1
        assert summary.kickoff_messages_excluded == 1
        assert summary.questions_asked == 1

    def test_no_typed_message_in_window_has_no_kickoff(self, tmp_path: Path) -> None:
        path = write_rollout(
            tmp_path / "r.jsonl",
            [rollout_meta(), rollout_reply(IN_WINDOW, "u1")],
        )

        summary = _read(path)

        assert summary.kickoff_messages_excluded == 0
        assert summary.typed_messages == 0
        assert summary.question_replies == 1
        assert summary.tokens is None

    @pytest.mark.parametrize(
        "separator",
        [chr(0x2028), chr(0x2029), chr(0x85)],
        ids=["line", "paragraph", "next-line"],
    )
    def test_raw_line_separator_inside_a_string(
        self, tmp_path: Path, separator: str
    ) -> None:
        path = write_rollout(
            tmp_path / "r.jsonl",
            [rollout_meta(), rollout_user(IN_WINDOW, "u1", f"kick{separator}off")],
            ensure_ascii=False,
        )

        assert _read(path).kickoff_messages_excluded == 1

    def test_no_message_text_is_retained(self, tmp_path: Path) -> None:
        path = write_rollout(
            tmp_path / "r.jsonl",
            [
                rollout_meta(),
                rollout_user(IN_WINDOW, "u1", "kickoff secret"),
                rollout_reply(IN_WINDOW + timedelta(minutes=1), "u2"),
            ],
        )

        dumped = json.dumps(asdict(_read(path)))

        assert "secret" not in dumped
        assert "private" not in dumped


class TestCoverage:
    """Absent data is unknown, never zero."""

    def test_window_that_misses_every_record_is_unknown(self, tmp_path: Path) -> None:
        path = write_rollout(
            tmp_path / "r.jsonl",
            [
                rollout_meta(),
                rollout_tokens(BEFORE_WINDOW, inp=50, cached=20, out=5),
                rollout_user(BEFORE_WINDOW, "u0", "kickoff"),
                rollout_ask(IN_WINDOW),
                rollout_reply(WINDOW_END, "u1"),
            ],
        )

        assert _read(path) == UNKNOWN_ORCHESTRATOR

    def test_no_user_message_anywhere_leaves_the_counts_unknown(
        self, tmp_path: Path
    ) -> None:
        path = write_rollout(
            tmp_path / "r.jsonl",
            [
                rollout_meta(),
                rollout_tokens(IN_WINDOW, inp=50, cached=20, out=5),
                rollout_ask(IN_WINDOW),
            ],
        )

        assert _read(path) == replace(
            UNKNOWN_ORCHESTRATOR,
            tokens=FlowTokens(
                uncached_input_tokens=30, output_tokens=5, cached_input_tokens=20
            ),
        )

    def test_covered_window_with_nothing_to_count_is_zero(self, tmp_path: Path) -> None:
        path = write_rollout(
            tmp_path / "r.jsonl",
            [
                rollout_meta(),
                rollout_user(BEFORE_WINDOW, "u0", "kickoff"),
                rollout_tokens(IN_WINDOW, inp=50, cached=20, out=5),
            ],
        )

        summary = _read(path)

        assert summary.question_replies == 0
        assert summary.typed_messages == 0
        assert summary.kickoff_messages_excluded == 0
        assert summary.questions_asked == 0


class TestUnreadable:
    def test_missing_file(self, tmp_path: Path) -> None:
        assert _read(tmp_path / "absent.jsonl") == UNKNOWN_ORCHESTRATOR

    def test_torn_last_line(self, tmp_path: Path) -> None:
        path = write_rollout(tmp_path / "r.jsonl", [rollout_meta()])
        path.write_text(path.read_text() + '{"torn')

        assert _read(path) == UNKNOWN_ORCHESTRATOR

    def test_no_session_meta_is_unrecognized(self, tmp_path: Path) -> None:
        path = write_rollout(
            tmp_path / "r.jsonl", [rollout_tokens(IN_WINDOW, inp=1, cached=0, out=1)]
        )

        assert _read(path) == UNKNOWN_ORCHESTRATOR

    def test_non_object_line_is_unrecognized(self, tmp_path: Path) -> None:
        path = tmp_path / "r.jsonl"
        path.write_text(json.dumps(rollout_meta()) + "\n[1, 2]\n")

        assert _read(path) == UNKNOWN_ORCHESTRATOR

    def test_bad_timestamp_is_unrecognized(self, tmp_path: Path) -> None:
        reply = rollout_reply(IN_WINDOW, "u1")
        reply["timestamp"] = "not a time"
        path = write_rollout(tmp_path / "r.jsonl", [rollout_meta(), reply])

        assert _read(path) == UNKNOWN_ORCHESTRATOR

    @pytest.mark.parametrize(
        "broken",
        [
            _tokens_without_cached,
            _total_usage_is_a_list,
            _user_message_without_id,
            _content_is_a_string,
            _timestamp_is_an_int,
        ],
    )
    def test_unrecognized_record_shape(
        self, tmp_path: Path, broken: Callable[[], dict[str, object]]
    ) -> None:
        # The good kickoff keeps the window covered: skipping the broken record
        # instead of refusing the file would not give unknown.
        path = write_rollout(
            tmp_path / "r.jsonl",
            [rollout_meta(), rollout_user(IN_WINDOW, "u0", "kickoff"), broken()],
        )

        assert _read(path) == UNKNOWN_ORCHESTRATOR

    def test_unknown_has_every_field_none(self) -> None:
        assert set(asdict(UNKNOWN_ORCHESTRATOR).values()) == {None}
