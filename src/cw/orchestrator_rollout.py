"""Counts and token totals from an orchestrator's codex rollout file (#4244).

``cw usage-report --flow --orchestrator-rollout <file>`` reads the codex
rollout (``~/.codex/sessions/.../rollout-*.jsonl``) of the session that
orchestrated a sprint. It is the only record of the human's replies and of the
orchestrator's own token spend. The format belongs to codex, not cw, so the
reader is strict: a missing or unreadable file, any line that is not a JSON
object (a torn last line included), a file with no ``session_meta`` line or a
used record with an unparseable timestamp gives :data:`UNKNOWN_ORCHESTRATOR`,
every field ``None``, never zero. So does a window that holds neither a
``token_count`` sample nor a ``UserMessage`` item: the file does not cover it.
A file with no ``UserMessage`` item anywhere is format drift (an orchestrator
session has at least a kickoff message), so the message and ask counts are
``None`` and only ``tokens`` is reported.

Read inside ``[since, until)`` by each record's ``timestamp``:

- ``tokens``: the last cumulative ``token_count`` sample
  (``info.total_token_usage``) in the window minus the last one before it (zero
  when there is none); ``None`` with no sample in the window.
- ``question_replies``: ``UserMessage`` items whose text opens with the
  ``<send_user_message_question_reply>`` tag, deduplicated by item id.
- ``kickoff_messages_excluded`` and ``typed_messages``: untagged ``UserMessage``
  items; the first one in the window is the kickoff and is not counted as a
  reply. Items opening with any other tag are injected, not typed.
- ``questions_asked``: ``request_user_input_async`` function calls.

Only counts are kept: no message text, id or path reaches the summary.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from cw.usage_flow import FlowTokens

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

#: The tag codex puts around the answer to a ``request_user_input_async`` ask.
REPLY_TAG: Final = "send_user_message_question_reply"
#: The function call that asks the human a question.
ASK_FUNCTION: Final = "request_user_input_async"

_OPENING_TAG_RE: Final = re.compile(r"\s*<([a-z_]+)[\s>]")
_TOKEN_FIELDS: Final = ("input_tokens", "cached_input_tokens", "output_tokens")


@dataclass(frozen=True)
class OrchestratorSummary:
    """Fleet-level orchestrator figures; ``None`` means unknown."""

    question_replies: int | None
    typed_messages: int | None
    kickoff_messages_excluded: int | None
    questions_asked: int | None
    tokens: FlowTokens | None


UNKNOWN_ORCHESTRATOR: Final = OrchestratorSummary(
    question_replies=None,
    typed_messages=None,
    kickoff_messages_excluded=None,
    questions_asked=None,
    tokens=None,
)


class _UnrecognizedError(ValueError):
    """The rollout does not have the shape this reader knows."""


def _records(path: Path) -> list[dict[str, object]]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _UnrecognizedError from exc
    records: list[dict[str, object]] = []
    # Not splitlines(): it also splits on U+2028, U+2029 and U+0085, which JSON
    # allows raw inside a string.
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise _UnrecognizedError from exc
        if not isinstance(record, dict):
            raise _UnrecognizedError
        records.append(record)
    if not any(r.get("type") == "session_meta" for r in records):
        raise _UnrecognizedError
    return records


def _timestamp(record: Mapping[str, object]) -> datetime:
    raw = record.get("timestamp")
    if not isinstance(raw, str):
        raise _UnrecognizedError
    try:
        value = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise _UnrecognizedError from exc
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _payload(record: Mapping[str, object]) -> Mapping[str, object]:
    payload = record.get("payload")
    return payload if isinstance(payload, dict) else {}


def _token_sample(payload: Mapping[str, object]) -> tuple[int, int, int] | None:
    """``(input, cached, output)`` of a ``token_count`` payload; None if absent."""
    info = payload.get("info")
    if not isinstance(info, dict):
        return None
    total = info.get("total_token_usage")
    if not isinstance(total, dict):
        raise _UnrecognizedError
    inp, cached, out = (total.get(name) for name in _TOKEN_FIELDS)
    if not (isinstance(inp, int) and isinstance(cached, int) and isinstance(out, int)):
        raise _UnrecognizedError
    return inp, cached, out


def _user_message(payload: Mapping[str, object]) -> tuple[str, str] | None:
    """``(item id, opening tag or "")`` of a ``UserMessage`` item, else None."""
    if payload.get("type") != "item_completed":
        return None
    item = payload.get("item")
    if not isinstance(item, dict) or item.get("type") != "UserMessage":
        return None
    item_id = item.get("id")
    content = item.get("content")
    if not isinstance(item_id, str) or not isinstance(content, list):
        raise _UnrecognizedError
    text = "".join(
        str(part.get("text", "")) for part in content if isinstance(part, dict)
    )
    match = _OPENING_TAG_RE.match(text)
    return item_id, match.group(1) if match else ""


def _tokens(
    before: tuple[int, int, int] | None, last: tuple[int, int, int] | None
) -> FlowTokens | None:
    if last is None:
        return None
    base = before or (0, 0, 0)
    inp, cached, out = (now - then for now, then in zip(last, base, strict=True))
    return FlowTokens(
        uncached_input_tokens=inp - cached,
        output_tokens=out,
        cached_input_tokens=cached,
    )


@dataclass
class _Fold:
    before: tuple[int, int, int] | None = None
    last: tuple[int, int, int] | None = None
    asks: int = 0
    #: A ``UserMessage`` item anywhere in the file, inside the window or not.
    any_message: bool = False


def _fold(
    records: list[dict[str, object]], since: datetime, until: datetime
) -> OrchestratorSummary:
    fold = _Fold()
    messages: dict[str, tuple[datetime, str]] = {}
    for record in records:
        payload = _payload(record)
        kind = payload.get("type")
        if kind == "token_count" and (sample := _token_sample(payload)) is not None:
            at = _timestamp(record)
            if at < since:
                fold.before = sample
            elif at < until:
                fold.last = sample
            continue
        message = _user_message(payload)
        if message is not None:
            fold.any_message = True
            at = _timestamp(record)
            if since <= at < until:
                messages.setdefault(message[0], (at, message[1]))
        elif kind == "function_call" and payload.get("name") == ASK_FUNCTION:
            fold.asks += since <= _timestamp(record) < until
    if fold.last is None and not messages:
        return UNKNOWN_ORCHESTRATOR
    tokens = _tokens(fold.before, fold.last)
    if not fold.any_message:
        return replace(UNKNOWN_ORCHESTRATOR, tokens=tokens)
    ordered = sorted(messages.values(), key=lambda m: m[0])
    untagged = sum(1 for _, tag in ordered if not tag)
    kickoff = min(untagged, 1)
    return OrchestratorSummary(
        question_replies=sum(1 for _, tag in ordered if tag == REPLY_TAG),
        typed_messages=untagged - kickoff,
        kickoff_messages_excluded=kickoff,
        questions_asked=fold.asks,
        tokens=tokens,
    )


def read_orchestrator_rollout(
    path: Path, *, since: datetime, until: datetime
) -> OrchestratorSummary:
    """Fold *path* over ``[since, until)``; unknown on any unrecognized input."""
    try:
        return _fold(_records(path), since.astimezone(UTC), until.astimezone(UTC))
    except _UnrecognizedError:
        return UNKNOWN_ORCHESTRATOR
