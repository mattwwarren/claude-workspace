"""Token usage read from a Claude session transcript (#4101, RFC 0022 M1).

A DAG leaf: the standard library and ``cw.models.usage`` only, so the Stop
hook (and later reports) can import it without a cycle. It takes already
resolved paths, does no discovery, and never logs: a decode error is dropped
without formatting the offending line, and transcript text never reaches a
log record.

One transcript streams each assistant message as two or three records that
share ``message.id`` and carry the same usage, so every file is deduped on
that id before it is summed. Per id the record with the largest
``output_tokens`` wins, and the first wins a tie. A main transcript and its
subagent transcripts are each deduped on their own, then merged per set.

Token mapping follows ``cw.claude_review._roles._usage_metrics``:
``input_tokens`` is input plus cache read plus cache write, with the cache read
as ``cached_input_tokens`` and the cache write as ``cache_write_input_tokens``
(both subsets of ``input_tokens``). The figure is therefore dominated by cache
reads and is not a billing proxy. No dollar cost is ever produced.

``effort_levels`` (#4674) names the distinct top-level ``effort`` strings on the
main transcript's assistant records, synthetic records and subagents excluded.
Only what the transcript says is recorded: an empty list is unknown, and a level
is named even when no record carried usable usage.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final, NamedTuple

from cw.models.usage import (
    USAGE_UNKNOWN_MODEL,
    SessionUsage,
    TokenTotals,
    UsageStage,
    UsageState,
    UsageUnavailableReason,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

_ASSISTANT: Final = "assistant"
_SYNTHETIC_MODEL: Final = "<synthetic>"


class _Turn(NamedTuple):
    """One usable assistant message: its model and the four summed counts."""

    model: str
    input_tokens: int
    cache_write: int
    cache_read: int
    output_tokens: int


class _Scan:
    """What one transcript file holds, deduped on ``message.id``.

    ``None`` stands for a message whose usage carried no usable count.
    """

    def __init__(self) -> None:
        self.by_id: dict[str, _Turn | None] = {}
        self.anonymous: list[_Turn | None] = []
        self.start_context: int | None = None
        self.start_decided = False
        self.efforts: set[str] = set()

    def turns(self) -> list[_Turn | None]:
        return [*self.by_id.values(), *self.anonymous]

    def add(self, message_id: object, turn: _Turn | None) -> None:
        if not isinstance(message_id, str):
            self.anonymous.append(turn)
            return
        if message_id not in self.by_id:
            self.by_id[message_id] = turn
            return
        held = self.by_id[message_id]
        if turn is not None and (
            held is None or turn.output_tokens > held.output_tokens
        ):
            self.by_id[message_id] = turn


def _as_int(value: object) -> int | None:
    """*value* when it is a real ``int`` (a ``bool`` is not), else ``None``."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _decode(line: str) -> dict[str, object] | None:
    """The line as a JSON object, or ``None``; never fatal, never formatted."""
    try:
        decoded = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return decoded if isinstance(decoded, dict) else None


def _turn(model: str, usage: dict[str, object]) -> _Turn | None:
    counts = (
        _as_int(usage.get("input_tokens")),
        _as_int(usage.get("cache_creation_input_tokens")),
        _as_int(usage.get("cache_read_input_tokens")),
        _as_int(usage.get("output_tokens")),
    )
    if all(count is None for count in counts):
        return None
    given, cache_write, cache_read, output = (count or 0 for count in counts)
    return _Turn(model, given, cache_write, cache_read, output)


def _start_context(usage: dict[str, object]) -> int | None:
    """Prompt size of a turn, or ``None`` when any component is not an int."""
    parts = (
        _as_int(usage.get("input_tokens")),
        _as_int(usage.get("cache_creation_input_tokens")),
        _as_int(usage.get("cache_read_input_tokens")),
    )
    if any(part is None for part in parts):
        return None
    return sum(part for part in parts if part is not None)


def _scan_line(scan: _Scan, record: dict[str, object]) -> None:
    raw_message = record.get("message")
    message = raw_message if isinstance(raw_message, dict) else {}
    model = message.get("model")
    if model == _SYNTHETIC_MODEL:
        return
    effort = record.get("effort")
    if isinstance(effort, str) and effort:
        scan.efforts.add(effort)
    raw_usage = message.get("usage")
    usage = raw_usage if isinstance(raw_usage, dict) else None
    if usage is not None and not scan.start_decided:
        scan.start_decided = True
        scan.start_context = _start_context(usage)
    turn = None
    if usage is not None:
        turn = _turn(model if isinstance(model, str) else USAGE_UNKNOWN_MODEL, usage)
    scan.add(message.get("id"), turn)


def _scan(path: Path) -> _Scan:
    """Stream *path* into a :class:`_Scan`; ``OSError`` propagates to the caller."""
    scan = _Scan()
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if _ASSISTANT not in line:
                continue
            record = _decode(line)
            if record is not None and record.get("type") == _ASSISTANT:
                _scan_line(scan, record)
    return scan


def _usable(turns: Iterable[_Turn | None]) -> list[_Turn]:
    return [turn for turn in turns if turn is not None]


def _add_turn(totals: TokenTotals, turn: _Turn) -> None:
    totals.input_tokens += turn.input_tokens + turn.cache_write + turn.cache_read
    totals.cached_input_tokens += turn.cache_read
    totals.cache_write_input_tokens += turn.cache_write
    totals.output_tokens += turn.output_tokens
    totals.turns += 1


def _by_model(turns: Iterable[_Turn]) -> dict[str, TokenTotals]:
    totals: dict[str, TokenTotals] = {}
    for turn in turns:
        _add_turn(totals.setdefault(turn.model, TokenTotals()), turn)
    return totals


def _unavailable(reason: UsageUnavailableReason) -> SessionUsage:
    return SessionUsage(state=UsageState.UNAVAILABLE, unavailable_reason=reason)


def _scan_subagents(paths: Sequence[Path]) -> tuple[list[_Turn], int, int]:
    """Usable turns, readable-file count and unreadable-file count of *paths*."""
    turns: list[_Turn] = []
    readable = unreadable = 0
    for path in paths:
        try:
            scan = _scan(path)
        except OSError:
            unreadable += 1
            continue
        readable += 1
        turns.extend(_usable(scan.turns()))
    return turns, readable, unreadable


def read_transcript_usage(
    transcript: Path | None, subagent_transcripts: Sequence[Path] = ()
) -> SessionUsage:
    """Sum the usage of one main transcript and its subagent transcripts.

    An unavailable result is never zero: a missing path is
    ``TRANSCRIPT_MISSING``, an ``OSError`` is ``TRANSCRIPT_UNREADABLE``, and a
    readable file with no usable usage is ``NO_USAGE_BLOCK``. Assistant
    records without usable counts make the record ``PARTIAL`` with
    ``unavailable_turns`` set. Subagents are read only once the main file was.
    """
    if transcript is None:
        return _unavailable(UsageUnavailableReason.TRANSCRIPT_MISSING)
    try:
        main = _scan(transcript)
    except FileNotFoundError:
        return _unavailable(UsageUnavailableReason.TRANSCRIPT_MISSING)
    except OSError:
        return _unavailable(UsageUnavailableReason.TRANSCRIPT_UNREADABLE)

    sub_turns, sub_readable, sub_unreadable = _scan_subagents(subagent_transcripts)
    turns = main.turns()
    counted = _usable(turns)
    unavailable_turns = len(turns) - len(counted)
    base = SessionUsage(
        state=UsageState.UNAVAILABLE,
        unavailable_turns=unavailable_turns,
        unavailable_reason=UsageUnavailableReason.NO_USAGE_BLOCK,
        subagents=_by_model(sub_turns),
        subagent_transcripts=sub_readable,
        effort_levels=sorted(main.efforts),
    )
    if not counted:
        return base

    stage_total = TokenTotals()
    for turn in counted:
        _add_turn(stage_total, turn)
    state = UsageState.RECORDED
    reason: UsageUnavailableReason | None = None
    if unavailable_turns:
        state, reason = UsageState.PARTIAL, UsageUnavailableReason.NO_USAGE_BLOCK
    elif sub_unreadable:
        state = UsageState.PARTIAL
        reason = UsageUnavailableReason.TRANSCRIPT_UNREADABLE
    return base.model_copy(
        update={
            "state": state,
            "unavailable_reason": reason,
            "by_model": _by_model(counted),
            "by_stage": {UsageStage.SESSION: stage_total},
            "start_context_tokens": main.start_context,
        }
    )
