"""``cw.claude_usage``: the Claude transcript usage reader (#4101, RFC 0022 M1).

Leaf, model-pin and contract tests. The hook-level wiring is covered in
``tests/test_cli_stop_hook_usage_prepare.py``. The redacted-capture fixtures
under ``tests/fixtures/claude_usage`` are copied byte for byte, so the
truncated tail and the nulls survive.
"""

from __future__ import annotations

import ast
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

import pytest
from click.testing import CliRunner

from cw import claude_usage
from cw.claude_usage import read_transcript_usage
from cw.cli import main
from cw.config import load_state, save_state
from cw.models.usage import (
    SessionUsage,
    TokenTotals,
    UsageStage,
    UsageState,
    UsageUnavailableReason,
)
from tests._package_split_helpers import _run_cold
from tests._queue_peek_helpers import make_transcript
from tests._shared.session_seeding import _make_daemon_session
from tests.test_stage_preflight_imports import _every_import

if TYPE_CHECKING:
    from types import TracebackType

_FIXTURES = Path(__file__).parent / "fixtures" / "claude_usage"
_LEAF = Path(claude_usage.__file__)
_LEAF_LINE_CEILING = 300
_MARKER = "MARKER-7f3a9c-transcript-text"
_DEEP_NESTING = 100_000


def _copy(name: str, dest: Path) -> Path:
    dest.write_bytes((_FIXTURES / name).read_bytes())
    return dest


def _main(tmp_path: Path) -> Path:
    return _copy("main.jsonl", tmp_path / "main.jsonl")


def _usage_dict(
    input_tokens: object, cache_creation: object, cache_read: object, output: object
) -> dict[str, object]:
    return {
        "input_tokens": input_tokens,
        "cache_creation_input_tokens": cache_creation,
        "cache_read_input_tokens": cache_read,
        "output_tokens": output,
    }


def _assistant(
    message_id: str | None,
    model: str | None,
    usage: dict[str, object] | None,
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": []}
    if message_id is not None:
        message["id"] = message_id
    if model is not None:
        message["model"] = model
    if usage is not None:
        message["usage"] = usage
    return {"type": "assistant", "message": message}


def _write(path: Path, records: list[dict[str, Any]]) -> Path:
    make_transcript(path, records)
    return path


def _raw(path: Path, *lines: str) -> Path:
    path.write_bytes("".join(f"{line}\n" for line in lines).encode("utf-8"))
    return path


# ---------------------------------------------------------------------------
# R3 mapping, fixture totals
# ---------------------------------------------------------------------------


def test_token_mapping_follows_the_claude_review_precedent(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [_assistant("msg_1", "m1", _usage_dict(2, 100, 1000, 10))],
    )

    usage = read_transcript_usage(path)

    assert usage.state is UsageState.RECORDED
    assert usage.by_model == {
        "m1": TokenTotals(
            input_tokens=1102,
            cached_input_tokens=1000,
            cache_write_input_tokens=100,
            output_tokens=10,
            reasoning_tokens=0,
            turns=1,
        )
    }


def test_fixture_totals(tmp_path: Path) -> None:
    subagent = _copy("subagent.jsonl", tmp_path / "agent-a1.jsonl")

    usage = read_transcript_usage(_main(tmp_path), [subagent])

    assert usage.state is UsageState.PARTIAL
    assert usage.unavailable_turns == 1
    assert usage.unavailable_reason is UsageUnavailableReason.NO_USAGE_BLOCK
    assert usage.by_model["m1"] == TokenTotals(
        input_tokens=3155,
        cached_input_tokens=3000,
        cache_write_input_tokens=150,
        output_tokens=30,
        turns=2,
    )
    assert usage.by_model["m2"] == TokenTotals(
        input_tokens=501,
        cached_input_tokens=500,
        cache_write_input_tokens=0,
        output_tokens=5,
        turns=1,
    )
    assert usage.total_tokens == 3691
    assert usage.start_context_tokens == 1102
    assert usage.by_stage == {
        UsageStage.SESSION: TokenTotals(
            input_tokens=3656,
            cached_input_tokens=3500,
            cache_write_input_tokens=150,
            output_tokens=35,
            turns=3,
        )
    }
    assert usage.subagents == {
        "m1": TokenTotals(
            input_tokens=115,
            cached_input_tokens=100,
            cache_write_input_tokens=10,
            output_tokens=7,
            turns=1,
        )
    }
    assert usage.subagent_transcripts == 1
    assert "<synthetic>" not in usage.by_model
    assert "<synthetic>" not in usage.subagents
    assert "<synthetic>" not in usage.model_dump_json()


# ---------------------------------------------------------------------------
# R4 dedupe, synthetic and no-usage records
# ---------------------------------------------------------------------------


def test_tokens_equal_the_sum_over_distinct_ids_not_records(tmp_path: Path) -> None:
    records = [
        json.loads(line)
        for line in (_FIXTURES / "main.jsonl").read_text().splitlines()[:-1]
    ]
    assistant_records = [r for r in records if r["type"] == "assistant"]

    usage = read_transcript_usage(_main(tmp_path))

    counted = sum(t.turns for t in usage.by_model.values()) + usage.unavailable_turns
    assert len(assistant_records) > counted


@pytest.mark.parametrize(
    ("first", "second", "expected_input", "expected_output"),
    [
        pytest.param(
            (1, 0, 5, 4), (2, 0, 9, 10), 11, 10, id="later-higher-output-wins"
        ),
        pytest.param(
            (2, 0, 9, 10), (1, 0, 5, 4), 11, 10, id="earlier-higher-output-wins"
        ),
        pytest.param((2, 0, 9, 7), (1, 0, 5, 7), 11, 7, id="tie-keeps-the-first"),
    ],
)
def test_repeated_id_takes_the_usage_of_the_max_output_record(
    tmp_path: Path,
    first: tuple[int, int, int, int],
    second: tuple[int, int, int, int],
    expected_input: int,
    expected_output: int,
) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [
            _assistant("msg_1", "m1", _usage_dict(*first)),
            _assistant("msg_1", "m1", _usage_dict(*second)),
        ],
    )

    usage = read_transcript_usage(path)

    totals = usage.by_model["m1"]
    assert (totals.input_tokens, totals.output_tokens, totals.turns) == (
        expected_input,
        expected_output,
        1,
    )


def test_a_repeated_id_whose_later_record_lacks_usage_keeps_the_usable_one(
    tmp_path: Path,
) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [
            _assistant("msg_1", "m1", _usage_dict(2, 0, 9, 7)),
            _assistant("msg_1", "m1", None),
        ],
    )

    usage = read_transcript_usage(path)

    assert usage.state is UsageState.RECORDED
    assert usage.unavailable_turns == 0
    assert usage.by_model["m1"].turns == 1


def test_a_repeated_id_whose_first_record_lacks_usage_takes_the_later_one(
    tmp_path: Path,
) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [
            _assistant("msg_1", "m1", None),
            _assistant("msg_1", "m1", _usage_dict(2, 0, 9, 7)),
        ],
    )

    usage = read_transcript_usage(path)

    assert usage.state is UsageState.RECORDED
    assert usage.by_model["m1"].input_tokens == 11


def test_synthetic_records_never_reach_by_model(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [
            _assistant("msg_s", "<synthetic>", _usage_dict(0, 0, 0, 0)),
            _assistant("msg_1", "m1", _usage_dict(1, 0, 0, 1)),
        ],
    )

    usage = read_transcript_usage(path)

    assert list(usage.by_model) == ["m1"]
    assert usage.unavailable_turns == 0
    assert usage.state is UsageState.RECORDED


def test_record_without_a_usage_dict_counts_once_as_unavailable(
    tmp_path: Path,
) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [
            _assistant("msg_1", "m1", _usage_dict(1, 0, 0, 1)),
            _assistant("msg_2", "m1", None),
        ],
    )

    usage = read_transcript_usage(path)

    assert usage.state is UsageState.PARTIAL
    assert usage.unavailable_turns == 1


def test_all_null_usage_is_unavailable_never_zero(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [_assistant("msg_1", "m1", _usage_dict(None, None, None, "x"))],
    )

    usage = read_transcript_usage(path)

    assert usage.state is UsageState.UNAVAILABLE
    assert usage.unavailable_reason is UsageUnavailableReason.NO_USAGE_BLOCK
    assert usage.unavailable_reason is not UsageUnavailableReason.USAGE_FIELDS_NULL
    assert usage.by_model == {}
    assert usage.total_tokens is None
    assert usage.unavailable_turns == 1


def test_bool_counts_are_not_ints(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [_assistant("msg_1", "m1", _usage_dict(True, False, True, False))],
    )

    usage = read_transcript_usage(path)

    assert usage.state is UsageState.UNAVAILABLE
    assert usage.by_model == {}


def test_a_partly_null_usage_dict_counts_the_present_fields(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [_assistant("msg_1", "m1", _usage_dict(3, None, None, 4))],
    )

    usage = read_transcript_usage(path)

    assert usage.state is UsageState.RECORDED
    assert usage.by_model["m1"].input_tokens == 3
    assert usage.by_model["m1"].output_tokens == 4


def test_a_missing_model_is_keyed_under_the_unknown_model(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [_assistant("msg_1", None, _usage_dict(1, 0, 0, 1))],
    )

    usage = read_transcript_usage(path)

    assert list(usage.by_model) == ["unknown"]


def test_id_less_records_are_each_their_own_turn(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [
            _assistant(None, "m1", _usage_dict(1, 0, 0, 1)),
            _assistant(None, "m1", _usage_dict(1, 0, 0, 1)),
        ],
    )

    usage = read_transcript_usage(path)

    assert usage.by_model["m1"].turns == 2


def test_non_dict_message_is_one_unavailable_record(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [
            {"type": "assistant", "message": "not-a-dict"},
            _assistant("msg_1", "m1", _usage_dict(1, 0, 0, 1)),
        ],
    )

    usage = read_transcript_usage(path)

    assert usage.state is UsageState.PARTIAL
    assert usage.unavailable_turns == 1


def test_non_dict_json_and_non_assistant_lines_are_ignored(tmp_path: Path) -> None:
    path = _raw(
        tmp_path / "t.jsonl",
        "[1, 2, 3]",
        '"a string mentioning assistant"',
        json.dumps({"type": "user", "note": "assistant"}),
        json.dumps(_assistant("msg_1", "m1", _usage_dict(1, 0, 0, 1))),
    )

    usage = read_transcript_usage(path)

    assert usage.state is UsageState.RECORDED
    assert usage.unavailable_turns == 0
    assert usage.by_model["m1"].turns == 1


# ---------------------------------------------------------------------------
# R5 matrix
# ---------------------------------------------------------------------------


class _FakeHandle:
    """A readable handle that yields one good line, then raises ``OSError``."""

    def __init__(self) -> None:
        self._done = False

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    def __iter__(self) -> _FakeHandle:
        return self

    def __next__(self) -> str:
        if self._done:
            msg = "disk went away"
            raise OSError(msg)
        self._done = True
        return json.dumps(_assistant("msg_1", "m1", _usage_dict(1, 0, 0, 1))) + "\n"


def _transcript_none(_tmp: Path, _mp: pytest.MonkeyPatch) -> Path | None:
    return None


def _transcript_nonexistent(tmp: Path, _mp: pytest.MonkeyPatch) -> Path | None:
    return tmp / "absent.jsonl"


def _transcript_permission(tmp: Path, mp: pytest.MonkeyPatch) -> Path | None:
    path = _raw(tmp / "denied.jsonl", "{}")
    real_open = Path.open

    def _open(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == path:
            raise PermissionError(13, "denied")
        return real_open(self, *args, **kwargs)

    mp.setattr(Path, "open", _open)
    return path


def _transcript_directory(tmp: Path, _mp: pytest.MonkeyPatch) -> Path | None:
    path = tmp / "a-dir.jsonl"
    path.mkdir()
    return path


def _transcript_mid_iteration(tmp: Path, mp: pytest.MonkeyPatch) -> Path | None:
    path = _raw(tmp / "flaky.jsonl", "{}")
    real_open = Path.open

    def _open(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == path:
            return _FakeHandle()
        return real_open(self, *args, **kwargs)

    mp.setattr(Path, "open", _open)
    return path


@pytest.mark.parametrize(
    ("build", "reason"),
    [
        pytest.param(
            _transcript_none, UsageUnavailableReason.TRANSCRIPT_MISSING, id="none"
        ),
        pytest.param(
            _transcript_nonexistent,
            UsageUnavailableReason.TRANSCRIPT_MISSING,
            id="nonexistent",
        ),
        pytest.param(
            _transcript_permission,
            UsageUnavailableReason.TRANSCRIPT_UNREADABLE,
            id="permission-error",
        ),
        pytest.param(
            _transcript_directory,
            UsageUnavailableReason.TRANSCRIPT_UNREADABLE,
            id="directory",
        ),
        pytest.param(
            _transcript_mid_iteration,
            UsageUnavailableReason.TRANSCRIPT_UNREADABLE,
            id="oserror-mid-iteration",
        ),
    ],
)
def test_unreadable_matrix_is_unavailable_with_the_exact_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    build: Any,
    reason: UsageUnavailableReason,
) -> None:
    path = build(tmp_path, monkeypatch)

    usage = read_transcript_usage(path)

    assert usage.state is UsageState.UNAVAILABLE
    assert usage.unavailable_reason is reason
    assert usage.by_model == {}
    assert usage.by_stage == {}
    assert usage.total_tokens is None


def _file_empty(tmp: Path) -> Path:
    return _raw(tmp / "e.jsonl")


def _file_user_only(tmp: Path) -> Path:
    return _write(tmp / "u.jsonl", [{"type": "user", "message": {"content": "x"}}])


def _file_synthetic_only(tmp: Path) -> Path:
    return _write(
        tmp / "s.jsonl",
        [_assistant("msg_s", "<synthetic>", _usage_dict(0, 0, 0, 0))],
    )


def _file_all_null(tmp: Path) -> Path:
    return _write(
        tmp / "n.jsonl",
        [_assistant("msg_n", "m1", _usage_dict(None, None, None, None))],
    )


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(_file_empty, id="empty"),
        pytest.param(_file_user_only, id="user-only"),
        pytest.param(_file_synthetic_only, id="synthetic-only"),
        pytest.param(_file_all_null, id="all-null-usage"),
    ],
)
def test_no_usable_record_is_no_usage_block(tmp_path: Path, build: Any) -> None:
    usage = read_transcript_usage(build(tmp_path))

    assert usage.state is UsageState.UNAVAILABLE
    assert usage.unavailable_reason is UsageUnavailableReason.NO_USAGE_BLOCK
    assert usage.by_model == {}
    assert usage.total_tokens is None


def test_undecodable_trailing_line_is_skipped_and_not_counted(tmp_path: Path) -> None:
    path = _main(tmp_path)

    usage = read_transcript_usage(path)

    assert path.read_bytes().rsplit(b"\n", 1)[-1].startswith(b'{"parentUuid"')
    assert usage.state is UsageState.PARTIAL
    assert usage.unavailable_turns == 1


def test_a_bad_byte_cannot_raise(tmp_path: Path) -> None:
    good = json.dumps(_assistant("msg_1", "m1", _usage_dict(1, 0, 0, 1)))
    path = tmp_path / "t.jsonl"
    path.write_bytes(b"\xff\xfe assistant\n" + good.encode() + b"\n")

    usage = read_transcript_usage(path)

    assert usage.state is UsageState.RECORDED
    assert usage.by_model["m1"].turns == 1


# ---------------------------------------------------------------------------
# Subagents
# ---------------------------------------------------------------------------


def test_subagent_unreadable_file_is_skipped_and_forces_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main = _write(
        tmp_path / "main.jsonl",
        [_assistant("msg_1", "m1", _usage_dict(1, 0, 0, 1))],
    )
    good = _copy("subagent.jsonl", tmp_path / "agent-good.jsonl")
    bad = tmp_path / "agent-bad.jsonl"
    bad.mkdir()

    usage = read_transcript_usage(main, [bad, good])

    assert usage.subagent_transcripts == 1
    assert usage.state is UsageState.PARTIAL
    assert usage.unavailable_reason is UsageUnavailableReason.TRANSCRIPT_UNREADABLE
    assert usage.subagents["m1"].output_tokens == 7


def test_unreadable_subagent_keeps_an_existing_reason(tmp_path: Path) -> None:
    main = _main(tmp_path)
    bad = tmp_path / "agent-bad.jsonl"
    bad.mkdir()

    usage = read_transcript_usage(main, [bad])

    assert usage.unavailable_reason is UsageUnavailableReason.NO_USAGE_BLOCK
    assert usage.subagent_transcripts == 0


def test_subagent_files_are_summed_per_model(tmp_path: Path) -> None:
    main = _write(
        tmp_path / "main.jsonl",
        [_assistant("msg_1", "m1", _usage_dict(1, 0, 0, 1))],
    )
    first = _copy("subagent.jsonl", tmp_path / "agent-a1.jsonl")
    second = _copy("subagent.jsonl", tmp_path / "agent-a2.jsonl")

    usage = read_transcript_usage(main, [first, second])

    assert usage.subagent_transcripts == 2
    assert usage.subagents["m1"].turns == 2
    assert usage.subagents["m1"].output_tokens == 14


def test_subagent_id_equal_to_a_main_id_is_not_deduped_against_main(
    tmp_path: Path,
) -> None:
    main = _write(
        tmp_path / "main.jsonl",
        [_assistant("msg_S1", "m1", _usage_dict(1, 0, 0, 1))],
    )
    sub = _copy("subagent.jsonl", tmp_path / "agent-a1.jsonl")

    usage = read_transcript_usage(main, [sub])

    assert usage.by_model["m1"].turns == 1
    assert usage.subagents["m1"].turns == 1


@pytest.mark.parametrize("main_kind", ["none", "missing", "unreadable"])
def test_subagents_are_not_read_when_main_is_missing_or_unreadable(
    tmp_path: Path, main_kind: str
) -> None:
    sub = _copy("subagent.jsonl", tmp_path / "agent-a1.jsonl")
    main: Path | None
    if main_kind == "none":
        main = None
    elif main_kind == "missing":
        main = tmp_path / "absent.jsonl"
    else:
        main = tmp_path / "dir.jsonl"
        main.mkdir()

    usage = read_transcript_usage(main, [sub])

    assert usage.subagents == {}
    assert usage.subagent_transcripts == 0


def test_subagents_are_still_summed_when_main_has_no_usage_block(
    tmp_path: Path,
) -> None:
    main = _raw(tmp_path / "main.jsonl")
    sub = _copy("subagent.jsonl", tmp_path / "agent-a1.jsonl")

    usage = read_transcript_usage(main, [sub])

    assert usage.state is UsageState.UNAVAILABLE
    assert usage.unavailable_reason is UsageUnavailableReason.NO_USAGE_BLOCK
    assert usage.by_model == {}
    assert usage.subagents["m1"].turns == 1
    assert usage.subagent_transcripts == 1


def test_subagent_records_without_usage_are_ignored(tmp_path: Path) -> None:
    main = _write(
        tmp_path / "main.jsonl",
        [_assistant("msg_1", "m1", _usage_dict(1, 0, 0, 1))],
    )
    sub = _write(
        tmp_path / "agent-a1.jsonl",
        [
            _assistant("msg_x", "m1", None),
            _assistant("msg_y", "m1", _usage_dict(2, 0, 0, 2)),
        ],
    )

    usage = read_transcript_usage(main, [sub])

    assert usage.state is UsageState.RECORDED
    assert usage.unavailable_turns == 0
    assert usage.subagents["m1"].turns == 1


# ---------------------------------------------------------------------------
# Effort levels (#4674)
# ---------------------------------------------------------------------------


def _with_effort(record: dict[str, Any], effort: object) -> dict[str, Any]:
    return {**record, "effort": effort}


def test_captured_effort_levels_are_sorted_and_distinct(tmp_path: Path) -> None:
    usage = read_transcript_usage(_copy("main_effort.jsonl", tmp_path / "m.jsonl"))

    assert usage.effort_levels == ["high", "medium"]
    assert usage.state is UsageState.RECORDED
    assert usage.by_model == {
        "m1": TokenTotals(
            input_tokens=2204,
            cached_input_tokens=2000,
            cache_write_input_tokens=200,
            output_tokens=30,
            turns=2,
        )
    }


def test_a_transcript_without_effort_names_no_level(tmp_path: Path) -> None:
    assert read_transcript_usage(_main(tmp_path)).effort_levels == []


@pytest.mark.parametrize(
    ("main_effort", "expected"),
    [pytest.param("high", ["high"], id="set"), pytest.param(None, [], id="unknown")],
)
def test_a_subagents_effort_is_not_included(
    tmp_path: Path, main_effort: str | None, expected: list[str]
) -> None:
    record = _assistant("msg_1", "m1", _usage_dict(1, 0, 0, 1))
    if main_effort is not None:
        record = _with_effort(record, main_effort)
    main = _write(tmp_path / "main.jsonl", [record])
    sub = _write(
        tmp_path / "agent-a1.jsonl",
        [_with_effort(_assistant("msg_2", "m1", _usage_dict(1, 0, 0, 1)), "medium")],
    )

    usage = read_transcript_usage(main, [sub])

    assert usage.subagent_transcripts == 1
    assert usage.effort_levels == expected


@pytest.mark.parametrize("effort", [None, "", 3, {"level": "high"}])
def test_an_effort_that_is_not_a_non_empty_string_is_ignored(
    tmp_path: Path, effort: object
) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [_with_effort(_assistant("msg_1", "m1", _usage_dict(1, 0, 0, 1)), effort)],
    )

    usage = read_transcript_usage(path)

    assert usage.state is UsageState.RECORDED
    assert usage.effort_levels == []


def test_effort_on_a_synthetic_record_is_ignored(tmp_path: Path) -> None:
    synthetic = _assistant("msg_s", "<synthetic>", _usage_dict(0, 0, 0, 0))
    path = _write(
        tmp_path / "t.jsonl",
        [
            _with_effort(synthetic, "low"),
            _with_effort(_assistant("msg_1", "m1", _usage_dict(1, 0, 0, 1)), "high"),
        ],
    )

    assert read_transcript_usage(path).effort_levels == ["high"]


def test_effort_is_recorded_when_no_usage_is_usable(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "t.jsonl", [_with_effort(_assistant("msg_1", "m1", None), "high")]
    )

    usage = read_transcript_usage(path)

    assert usage.state is UsageState.UNAVAILABLE
    assert usage.unavailable_reason is UsageUnavailableReason.NO_USAGE_BLOCK
    assert usage.effort_levels == ["high"]


def test_a_missing_transcript_names_no_effort_level(tmp_path: Path) -> None:
    assert read_transcript_usage(tmp_path / "absent.jsonl").effort_levels == []


# ---------------------------------------------------------------------------
# R7 start context
# ---------------------------------------------------------------------------


def test_start_context_skips_a_leading_synthetic_record(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [
            _assistant("msg_s", "<synthetic>", _usage_dict(0, 0, 0, 0)),
            _assistant("msg_1", "m1", _usage_dict(1, 20, 300, 1)),
        ],
    )

    assert read_transcript_usage(path).start_context_tokens == 321


def test_start_context_does_not_fall_through_a_null_first_record(
    tmp_path: Path,
) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [
            _assistant("msg_1", "m1", _usage_dict(None, None, None, None)),
            _assistant("msg_2", "m1", _usage_dict(1, 20, 300, 5)),
        ],
    )

    usage = read_transcript_usage(path)

    assert usage.start_context_tokens is None
    assert usage.by_model["m1"].output_tokens == 5


def test_start_context_is_none_when_any_component_is_not_an_int(
    tmp_path: Path,
) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [_assistant("msg_1", "m1", _usage_dict(1, 20, None, 5))],
    )

    assert read_transcript_usage(path).start_context_tokens is None


def test_start_context_skips_a_record_without_usage_before_the_first_one(
    tmp_path: Path,
) -> None:
    path = _write(
        tmp_path / "t.jsonl",
        [
            _assistant("msg_0", "m1", None),
            _assistant("msg_1", "m1", _usage_dict(1, 20, 300, 5)),
        ],
    )

    assert read_transcript_usage(path).start_context_tokens == 321


def test_a_subagent_never_sets_start_context(tmp_path: Path) -> None:
    main = _raw(tmp_path / "main.jsonl")
    sub = _copy("subagent.jsonl", tmp_path / "agent-a1.jsonl")

    assert read_transcript_usage(main, [sub]).start_context_tokens is None


# ---------------------------------------------------------------------------
# Log hygiene and fail-open per line
# ---------------------------------------------------------------------------


def test_the_reader_never_logs_transcript_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = _raw(
        tmp_path / "t.jsonl",
        json.dumps({"type": "assistant", "note": _MARKER}),
        f'{{"type": "assistant", "note": "{_MARKER}"',
        json.dumps(_assistant("msg_1", "m1", _usage_dict(1, 0, 0, 1))),
    )

    with caplog.at_level(logging.DEBUG):
        usage = read_transcript_usage(path)

    assert usage.state is UsageState.PARTIAL
    assert caplog.records == []
    assert _MARKER not in caplog.text


def test_a_deeply_nested_line_is_skipped_never_fatal(tmp_path: Path) -> None:
    path = _main(tmp_path)
    deep = '{"type": "assistant", "x": ' + "[" * _DEEP_NESTING + "\n"
    valid = json.dumps(_assistant("msg_Z", "m3", _usage_dict(1, 1, 1, 1))) + "\n"
    with path.open("ab") as handle:
        handle.write(b"\n" + deep.encode() + valid.encode())

    usage = read_transcript_usage(path)

    assert usage.unavailable_turns == 1
    assert usage.by_model["m3"].turns == 1
    assert usage.by_model["m1"].turns == 2


# ---------------------------------------------------------------------------
# Layering and size
# ---------------------------------------------------------------------------


def test_the_leaf_imports_only_cw_models_usage_and_the_stdlib() -> None:
    names = _every_import(ast.parse(_LEAF.read_text(encoding="utf-8")))

    cw_imports = {n for n in names if n == "cw" or n.startswith("cw.")}
    assert cw_imports <= {"cw.models.usage"}
    assert not [n for n in names if n.startswith(".")]


def test_the_leaf_imports_cold_without_the_rest_of_cw() -> None:
    _run_cold(
        "import sys\n"
        "import cw.claude_usage\n"
        "heavy = [m for m in sys.modules if m.startswith(("
        "'cw.dispatch', 'cw.reconcile', 'cw.cli', 'cw.executor'))]\n"
        "assert not heavy, heavy\n"
    )


def test_the_leaf_stays_under_its_line_ceiling() -> None:
    assert len(_LEAF.read_text(encoding="utf-8").splitlines()) <= _LEAF_LINE_CEILING


def test_the_leaf_carries_no_suppression_and_no_bare_exception() -> None:
    source = _LEAF.read_text(encoding="utf-8")

    assert "noqa" not in source
    assert "type: ignore" not in source
    assert "except Exception" not in source
    assert "logging" not in source


# ---------------------------------------------------------------------------
# Model and contract pins
# ---------------------------------------------------------------------------


def test_the_unavailable_reason_set_is_pinned() -> None:
    assert {r.value for r in UsageUnavailableReason} == {
        "no_output",
        "no_usage_block",
        "usage_fields_null",
        "turn_failed",
        "backend_output_unpinned",
        "transcript_missing",
        "transcript_unreadable",
    }


def test_session_usage_field_names_are_a_public_contract() -> None:
    assert set(SessionUsage.model_fields) == {
        "state",
        "by_stage",
        "by_model",
        "unavailable_turns",
        "unavailable_reason",
        "start_context_tokens",
        "subagents",
        "subagent_transcripts",
        "effort_levels",
    }
    bare = SessionUsage.model_validate({"state": "recorded"})
    assert bare.start_context_tokens is None
    assert bare.subagents == {}
    assert bare.subagent_transcripts == 0
    assert bare.effort_levels == []
    full = SessionUsage(
        state=UsageState.PARTIAL,
        start_context_tokens=5,
        subagents={"m1": TokenTotals(input_tokens=1)},
        subagent_transcripts=2,
        effort_levels=["high", "medium"],
    )
    assert SessionUsage.model_validate_json(full.model_dump_json()) == full


def test_session_show_json_carries_the_new_usage_keys(
    tmp_config_dir: Path,
) -> None:
    usage = SessionUsage(
        state=UsageState.UNAVAILABLE,
        unavailable_reason=UsageUnavailableReason.TRANSCRIPT_MISSING,
        start_context_tokens=7,
        subagents={"m1": TokenTotals(input_tokens=3)},
        subagent_transcripts=1,
    )
    state = load_state()
    state.sessions.append(_make_daemon_session(id="sess-show-4101", usage=usage))
    save_state(state)

    result = CliRunner().invoke(main, ["session", "show", "sess-show-4101", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    shown = payload["usage"]
    assert shown["unavailable_reason"] == "transcript_missing"
    assert shown["state"] == "unavailable"
    assert shown["start_context_tokens"] == 7
    assert shown["subagent_transcripts"] == 1
    assert shown["subagents"]["m1"]["input_tokens"] == 3


def test_subagents_are_excluded_from_total_tokens() -> None:
    usage = SessionUsage(
        state=UsageState.RECORDED,
        by_model={"m1": TokenTotals(input_tokens=10, output_tokens=5, turns=1)},
        subagents={"m1": TokenTotals(input_tokens=1000, output_tokens=500, turns=9)},
    )

    assert usage.total_tokens == 15
