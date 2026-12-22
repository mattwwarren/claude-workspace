"""Tests for cw.stage_verification.posted_text — the one redact-and-cap helper
(#2633)."""

from __future__ import annotations

from pathlib import Path

import pytest

import cw.codex_fix_loop
from cw.stage_verification.posted_text import (
    ADDED_LINE_MAX_CHARS,
    TRUNCATION_MARKER,
    WITHHELD,
    describe_added_line,
    is_secret_scanner,
    redact_and_cap,
    redact_and_cap_bytes,
    redacted_tail,
    withhold_secret_lines,
)
from tests._shared.cpu_bounds import run_within_cpu_budget
from tests._shared.secret_cut_cases import NEXT_LINE_SECRET_CASES, NEXT_LINE_VALUE

_TOKEN = "ghp_" + "a" * 36


class TestRedactAndCap:
    def test_redacts_before_capping(self) -> None:
        text = "x" * (ADDED_LINE_MAX_CHARS - 10) + _TOKEN

        out = redact_and_cap(text)

        assert "ghp_" not in out
        assert "<redacted>" in out

    def test_per_line_cap_defaults_to_120_chars(self) -> None:
        assert redact_and_cap("y" * 500) == "y" * 120 + TRUNCATION_MARKER

    def test_line_count_and_total_caps_are_honoured(self) -> None:
        text = "\n".join(f"line{i}" for i in range(10))

        by_lines = redact_and_cap(text, max_lines=3)
        by_total = redact_and_cap(text, max_total_chars=12)

        assert by_lines == "line0\nline1\nline2" + TRUNCATION_MARKER
        assert by_total == "line0\nline1\n" + TRUNCATION_MARKER
        assert by_lines.count(TRUNCATION_MARKER) == 1

    def test_empty_and_short_text_pass_through_unchanged(self) -> None:
        assert redact_and_cap("") == ""
        assert redact_and_cap("short\ntext") == "short\ntext"


class TestRedactAndCapBytes:
    def test_under_cap_text_passes_through(self) -> None:
        assert redact_and_cap_bytes("short\ntext", cap_bytes=100) == "short\ntext"

    def test_over_cap_multibyte_text_fits_and_ends_with_marker(self) -> None:
        out = redact_and_cap_bytes("é" * 500, cap_bytes=200)

        assert len(out.encode("utf-8")) <= 200
        assert out.endswith(TRUNCATION_MARKER)
        assert out.count(TRUNCATION_MARKER) == 1

    def test_byte_overflow_below_char_cap_is_cut(self) -> None:
        # 120 two-byte chars: under a 150-char cap, over a 150-byte cap.
        out = redact_and_cap_bytes("é" * 120, cap_bytes=150)

        assert len(out.encode("utf-8")) <= 150
        assert out.endswith(TRUNCATION_MARKER)

    def test_redacts_before_capping(self) -> None:
        out = redact_and_cap_bytes("x" * 50 + _TOKEN, cap_bytes=1000)

        assert "ghp_" not in out
        assert "<redacted>" in out

    def test_long_line_is_not_cut_at_the_posted_text_default(self) -> None:
        text = "y" * (ADDED_LINE_MAX_CHARS * 5)

        assert redact_and_cap_bytes(text, cap_bytes=10_000) == text

    def test_cut_never_splits_a_utf8_sequence(self) -> None:
        for cap in range(40, 60):
            out = redact_and_cap_bytes("é" * 100, cap_bytes=cap)

            out.encode("utf-8").decode("utf-8")
            assert len(out.encode("utf-8")) <= cap


class TestDescribeAddedLine:
    def test_plain_code_line_is_redacted_and_capped(self) -> None:
        assert describe_added_line("return compute(x)") == "return compute(x)"
        assert len(describe_added_line("z" * 300)) == 120 + len(TRUNCATION_MARKER)

    @pytest.mark.parametrize(
        "line",
        [
            'password = "hunter2"',
            "API_KEY = 'abc'",
            "self.secret: str = value",
            "aws_secret_access_key=x",
            'db_passwd = "p"',
            'token = "t"',
            '"password": "x"',
            "{'api_key': 'x'}",
        ],
    )
    def test_secret_named_assignment_is_withheld(self, line: str) -> None:
        assert describe_added_line(line) == WITHHELD

    def test_aws_key_id_is_withheld(self) -> None:
        assert describe_added_line("key = lookup('AKIAIOSFODNN7EXAMPLE')") == WITHHELD

    def test_non_secret_identifier_named_like_a_keyword_is_not_withheld(
        self,
    ) -> None:
        assert describe_added_line("monkey_patch = 1") == "monkey_patch = 1"

    def test_withhold_secret_lines_is_per_line(self) -> None:
        out = withhold_secret_lines("ok line\npassword=hunter2\nfine")

        assert out == f"ok line\n{WITHHELD}\nfine"


class TestRedactedTail:
    """Redaction must not eat the marker that gets a line withheld (#3935)."""

    @pytest.mark.parametrize(
        "line",
        ['token: str = "synthetic-pw"', 'token = "synthetic one two"'],
    )
    def test_secret_assignment_is_withheld_whole(self, line: str) -> None:
        assert redacted_tail(line) == WITHHELD

    def test_bare_marker_does_not_expose_the_next_assignment(self) -> None:
        out = redacted_tail("token:\npassword = synthetic-pw")

        assert "synthetic-pw" not in out


class TestRedactAndCapIsTheOnlyPostedPath:
    @pytest.mark.parametrize(
        ("subpackage", "module"),
        [
            ("codex_fix_loop", "constraints"),
            ("codex_fix_loop", "duplicate_reader"),
            ("stage_verification", "growth"),
            ("codex_fix_loop", "hook_failure"),
        ],
    )
    def test_guards_import_the_helper(self, subpackage: str, module: str) -> None:
        source = (Path(cw.__file__).parent / subpackage / f"{module}.py").read_text(
            encoding="utf-8"
        )

        assert "posted_text" in source
        assert "cw._text" not in source


@pytest.mark.parametrize(
    ("output", "hook_names", "expected"),
    [
        ("gitleaks found 1 leak", "", True),
        ("", "detect-secrets", True),
        ("", "secret-scan", True),
        ("E501 line too long", "ruff", False),
        ("error: incompatible types", "mypy", False),
    ],
)
def test_is_secret_scanner_matches_output_or_hook_name(
    output: str, hook_names: str, expected: bool
) -> None:
    assert is_secret_scanner(output, hook_names) is expected


# Next-line withholding (#4043): a secret ending at its operator has its value on
# the next line, which the per-line check alone cannot see.
_NEXT_LINE_VALUE = NEXT_LINE_VALUE
_NEXT_LINE_SHAPES = [
    *NEXT_LINE_SECRET_CASES,
    pytest.param("token:\n\n" + _NEXT_LINE_VALUE, id="blank-between"),
]
_JSON_ESCAPED_SHAPE = '{\\"token\\":\n' + _NEXT_LINE_VALUE


class TestNextLineWithholding:
    @pytest.mark.parametrize("text", _NEXT_LINE_SHAPES)
    def test_redacted_tail_withholds_the_value_line(self, text: str) -> None:
        out = redacted_tail(text)
        assert _NEXT_LINE_VALUE not in out
        assert WITHHELD in out

    @pytest.mark.parametrize("text", _NEXT_LINE_SHAPES)
    def test_withhold_secret_lines_withholds_the_value_line(self, text: str) -> None:
        out = withhold_secret_lines(text)
        assert _NEXT_LINE_VALUE not in out

    def test_redacted_tail_withholds_json_escaped_marker_value(self) -> None:
        assert _NEXT_LINE_VALUE not in withhold_secret_lines(_JSON_ESCAPED_SHAPE)
        assert _NEXT_LINE_VALUE not in redacted_tail(_JSON_ESCAPED_SHAPE)

    def test_chain_withholds_each_marker_value(self) -> None:
        text = "token:\npassword =\nsynthetic-pw"
        out = redacted_tail(text)
        assert "synthetic-pw" not in out

    def test_no_over_withholding_after_an_inline_value(self) -> None:
        assert withhold_secret_lines("token = abc\nnext line") == (
            f"{WITHHELD}\nnext line"
        )

    def test_error_marker_keeps_the_following_line(self) -> None:
        assert withhold_secret_lines("Error:\nvalue") == "Error:\nvalue"

    def test_marker_as_last_line_withholds_only_itself(self) -> None:
        assert withhold_secret_lines("ok\ntoken:") == f"ok\n{WITHHELD}"

    def test_withholding_stops_after_one_non_secret_value_line(self) -> None:
        out = withhold_secret_lines("token:\nvalue\nnext")
        assert out == f"{WITHHELD}\n{WITHHELD}\nnext"

    def test_describe_added_line_still_withholds_without_a_next_line(self) -> None:
        assert describe_added_line("token =") == WITHHELD


def test_aws_key_id_line_does_not_withhold_the_next_line() -> None:
    # An AWS key id has no operator to await a value after, so nothing is owed.
    key_id = "AKIA" + "A" * 16
    assert withhold_secret_lines(f"{key_id}\nnext line") == f"{WITHHELD}\nnext line"


class TestScannerCpuBudget:
    """The scanner is linear on adversarial input (#4043 review, MUST_FIX)."""

    @pytest.mark.parametrize(
        "line",
        [
            "passwordtoken" * 4000,
            "my_secret_token_" * 3000 + " no operator",
            "a.token-" * 8000,
            "password:" * 6000,
        ],
        ids=["keywords-run", "identifier-no-op", "dotted-dash-run", "colon-run"],
    )
    def test_long_adversarial_line_scans_in_budget(self, line: str) -> None:
        # CPU time, not wall clock (#4045, #4462). Quadratic scans took seconds
        # at 20-40 KB; linear is a few milliseconds.
        run_within_cpu_budget(lambda: withhold_secret_lines(line), ceiling_s=1.0)


class TestAssignmentScan:
    def test_non_secret_identifier_does_not_hide_a_secret_annotation(self) -> None:
        # `run:` is not a secret word, but its annotation span must not swallow
        # the `password=` assignment that follows it.
        assert withhold_secret_lines("run: password=synthetic-pw") == WITHHELD

    def test_inline_value_ending_in_equals_keeps_the_next_diagnostic_line(
        self,
    ) -> None:
        # A base64-padded inline value ends in `=`; it is not a bare marker, so the
        # following diagnostic line is not a value and must survive.
        out = withhold_secret_lines("token=QUJD==\nnext diagnostic line")
        assert out == f"{WITHHELD}\nnext diagnostic line"

    def test_secret_word_inside_a_longer_identifier_still_withholds(self) -> None:
        assert withhold_secret_lines("my-api-key=abc") == WITHHELD
