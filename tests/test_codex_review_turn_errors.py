"""Tests for cw.codex_review._turn_errors, the shared turn classifier (#4171)."""

from __future__ import annotations

import json

import pytest

from cw.codex_review import (
    CODEX_ERROR,
    CODEX_MODEL_CAPACITY,
    CODEX_USAGE_LIMIT,
    _classify_turn_failure,
    _is_codex_usage_limit_error,
    _terminal_message_detail,
)
from cw.codex_runner import CodexRunResult
from cw.stage_verification.posted_text import TRUNCATION_MARKER, WITHHELD
from tests._review_convergence_helpers import codex_audit_fixture
from tests._shared.codex_limit_streams import (
    USAGE_LIMIT_MESSAGE,
    usage_limit_result,
    usage_limit_stdout,
)

_CAPACITY = "Selected model is at capacity. Please try a different model."
#: The longest observed 0.177.1 wording: the purchase-more-credits variant
#: with a dated reset time.
_LONGEST = (
    "You\u2019ve hit your usage limit. Upgrade to Pro "
    "(https://chatgpt.com/explore/pro), visit "
    "https://chatgpt.com/codex/settings/usage to purchase more credits"
    " or try again at Dec 15th, 2026 3:05 PM."
)


def _line(event: dict[str, object]) -> str:
    return json.dumps(event) + "\n"


def _error_event_only(message: str) -> str:
    return _line({"type": "turn.started"}) + _line(
        {"type": "error", "message": message}
    )


class TestUsageLimitClassification:
    def test_the_fixture_classifies_as_a_usage_limit(self) -> None:
        assert _is_codex_usage_limit_error(usage_limit_result()) is True

    def test_the_curly_apostrophe_message_classifies(self) -> None:
        assert "\u2019" in USAGE_LIMIT_MESSAGE
        result = CodexRunResult(1, usage_limit_stdout(_LONGEST), "")
        assert _is_codex_usage_limit_error(result) is True

    def test_an_error_event_only_stream_classifies(self) -> None:
        result = CodexRunResult(1, _error_event_only(USAGE_LIMIT_MESSAGE), "")
        assert _is_codex_usage_limit_error(result) is True

    def test_the_phrase_in_an_agent_message_does_not_classify(self) -> None:
        stdout = _line(
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": USAGE_LIMIT_MESSAGE},
            }
        )
        assert _is_codex_usage_limit_error(CodexRunResult(1, stdout, "")) is False

    def test_the_phrase_on_stderr_does_not_classify(self) -> None:
        result = CodexRunResult(1, "", USAGE_LIMIT_MESSAGE)
        assert _is_codex_usage_limit_error(result) is False

    def test_a_clean_exit_does_not_classify(self) -> None:
        result = CodexRunResult(0, usage_limit_stdout(), "")
        assert _is_codex_usage_limit_error(result) is False

    def test_a_timeout_does_not_classify(self) -> None:
        result = CodexRunResult(-1, usage_limit_stdout(), "", timed_out=True)
        assert _is_codex_usage_limit_error(result) is False

    @pytest.mark.parametrize(
        "message",
        [
            "You have reached your spend cap for this workspace.",
            "Quota exceeded for this organization.",
            "Your workspace is out of credits.",
        ],
    )
    def test_other_limit_wordings_stay_codex_error(self, message: str) -> None:
        result = CodexRunResult(1, usage_limit_stdout(message), "")
        assert _is_codex_usage_limit_error(result) is False
        failed = _classify_turn_failure(result, label="IMPL")
        assert failed is not None
        assert failed.reason == CODEX_ERROR


class TestTerminalMessageDetail:
    def test_no_message_is_empty(self) -> None:
        assert (
            _terminal_message_detail(codex_audit_fixture("clean_no_tools.jsonl")) == ""
        )

    def test_a_secret_line_is_withheld(self) -> None:
        detail = _terminal_message_detail(usage_limit_stdout("api_key = sk-abc"))
        assert detail == WITHHELD

    def test_a_token_is_redacted(self) -> None:
        token = "ghp_" + "a" * 36
        detail = _terminal_message_detail(usage_limit_stdout(f"failed with {token}"))
        assert token not in detail

    def test_the_message_is_one_line(self) -> None:
        detail = _terminal_message_detail(usage_limit_stdout("first\n  second\tthird"))
        assert detail == "first second third"

    def test_the_message_is_capped_at_500(self) -> None:
        detail = _terminal_message_detail(usage_limit_stdout("x" * 900))
        assert detail == "x" * 500 + TRUNCATION_MARKER

    def test_the_longest_wording_keeps_its_reset_time(self) -> None:
        detail = _terminal_message_detail(usage_limit_stdout(_LONGEST))
        assert "try again at Dec 15th, 2026 3:05 PM." in detail


class TestClassifyTurnFailure:
    def test_a_clean_exit_is_none(self) -> None:
        assert _classify_turn_failure(CodexRunResult(0, "", ""), label="IMPL") is None

    @pytest.mark.parametrize("label", ["IMPL", "PLAN", "FINALIZE"])
    def test_a_usage_limit_headline(self, label: str) -> None:
        failed = _classify_turn_failure(usage_limit_result(), label=label)
        assert failed is not None
        assert failed.reason == CODEX_USAGE_LIMIT
        assert failed.retry_eligible is True
        assert failed.details == (
            f"the {label} turn hit a codex usage limit: {USAGE_LIMIT_MESSAGE}"
        )

    def test_capacity_keeps_its_sentence_and_appends_the_message(self) -> None:
        result = CodexRunResult(
            1, codex_audit_fixture("capacity_turn_failed.jsonl"), ""
        )
        failed = _classify_turn_failure(result, label="PLAN")
        assert failed is not None
        assert failed.reason == CODEX_MODEL_CAPACITY
        assert failed.retry_eligible is True
        assert (
            failed.details == f"the PLAN turn hit a model capacity limit: {_CAPACITY}"
        )

    def test_a_generic_failure_with_a_message(self) -> None:
        result = CodexRunResult(1, codex_audit_fixture("failed_turn.jsonl"), "boom")
        failed = _classify_turn_failure(result, label="FINALIZE")
        assert failed is not None
        assert failed.reason == CODEX_ERROR
        assert failed.retry_eligible is False
        assert failed.details == (
            "the FINALIZE turn exited 1: <redacted upstream error>; stderr: boom"
        )

    def test_a_generic_failure_without_a_message_keeps_its_shape(self) -> None:
        failed = _classify_turn_failure(CodexRunResult(2, "", "x"), label="IMPL")
        assert failed is not None
        assert failed.details == "the IMPL turn exited 2: x"

    def test_a_secret_on_stderr_is_redacted(self) -> None:
        stderr = "password = hunter2hunter2"
        failed = _classify_turn_failure(CodexRunResult(2, "", stderr), label="PLAN")
        assert failed is not None
        assert "hunter2" not in failed.details
