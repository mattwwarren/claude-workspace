"""JSONL audit-event parsing for ``codex exec --json`` (#1710).

``codex exec --json`` prints one JSON object per line to stdout for the
lifetime of a run: ``thread.started``, ``turn.started``, ``item.started`` /
``item.completed`` (one per tool call or agent message), and a terminal
``turn.completed`` (carrying a ``usage`` block) or ``turn.failed``. This module
turns that stream into a flat :class:`~cw.review_findings.ReviewerRunMetrics`
bag that ``_roles`` attaches to the per-role
:class:`~cw.review_findings.ReviewerRunRecord`.

Two properties are load-bearing:

- **It never raises and never logs.** Codex is a system we do not own, so a
  malformed, truncated, or entirely non-JSONL stdout degrades to all-``None`` /
  empty defaults rather than taking down a review that otherwise succeeded
  (R2). That same tolerance is what lets ``_run_codex_role`` feed the
  flag-rejection retry's non-JSONL stdout straight in with no special-casing.
  The malformed-stream *warning* lives in ``_roles`` — only that layer has the
  ``role`` / ``session_id`` needed to attribute it.
- **Unexpected item types are allowlisted, not denylisted.** Anything outside
  :data:`_EXPECTED_REVIEWER_ITEM_TYPES` is recorded in
  ``unexpected_tool_attempts`` — purely observational, never read by health,
  blocking, or gate logic (R4) — so a reviewer reaching for an MCP or web tool
  surfaces without this module having to guess codex's exact type strings.

The parsing idiom (per-line ``json.loads`` with ``JSONDecodeError: continue``,
then ``.get()`` field extraction) mirrors
:func:`cw.queue_peek.parse_transcript`, the tree's established defensive
line-oriented parser.
"""

from __future__ import annotations

import json

from cw.models.usage import TurnUsage, UsageUnavailable, UsageUnavailableReason
from cw.review_findings import ReviewerRunMetrics

# Item types a read-only reviewer role legitimately produces. Grounded in live
# captures from codex-cli 0.147.0 (``agent_message``, ``command_execution``);
# ``reasoning`` and ``error`` are included because they are documented sibling
# item types of the same stream. Anything else is recorded as an unexpected
# tool attempt rather than silently accepted.
_EXPECTED_REVIEWER_ITEM_TYPES = frozenset(
    {"agent_message", "command_execution", "reasoning", "error"}
)

# Wire event names.
_THREAD_STARTED = "thread.started"
_TURN_COMPLETED = "turn.completed"
_TURN_FAILED = "turn.failed"
_ITEM_STARTED = "item.started"
_ITEM_COMPLETED = "item.completed"
# A top-level stream error, printed before a ``turn.failed`` (#4171).
_ERROR_EVENT = "error"

# The item type whose presence proves the role actually executed a command.
_COMMAND_ITEM_TYPE = "command_execution"


def _as_int(value: object) -> int | None:
    """Return *value* as an int, or ``None`` when it is not a plain int.

    ``bool`` is rejected explicitly: it is an ``int`` subclass in Python, so a
    ``true`` in a usage field would otherwise silently become ``1``.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _empty_metrics(duration_seconds: float) -> ReviewerRunMetrics:
    """Return the all-default metrics bag for a run with no parseable events."""
    return ReviewerRunMetrics(
        thread_id=None,
        # Not observably present anywhere in codex-cli 0.147.0's event stream
        # (adopted assumption 1, #1710) — the field exists so a later codex
        # version can populate it without a schema change.
        effective_model=None,
        duration_seconds=duration_seconds,
        input_tokens=None,
        cached_input_tokens=None,
        output_tokens=None,
        reasoning_tokens=None,
        terminal_event=None,
        tool_call_counts={},
        had_command_evidence=False,
        unexpected_tool_attempts=[],
    )


def _iter_events(stdout: str) -> list[dict[str, object]]:
    """Return every line of *stdout* that parses into a JSON object."""
    events: list[dict[str, object]] = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


def _apply_item_event(
    event: dict[str, object], metrics: ReviewerRunMetrics, *, completed: bool
) -> None:
    """Fold one ``item.started``/``item.completed`` event into *metrics*.

    Counting is **completed-only** — a single tool call surfaces as both an
    ``item.started`` and an ``item.completed`` with the same item id, so
    counting both would double every tool call. The unexpected-type check
    scans both, because a role that *started* a disallowed tool is worth
    recording even if the call never completed.
    """
    item = event.get("item")
    if not isinstance(item, dict):
        return
    item_type = item.get("type")
    if not isinstance(item_type, str):
        return
    if item_type not in _EXPECTED_REVIEWER_ITEM_TYPES:
        attempts = metrics["unexpected_tool_attempts"]
        if item_type not in attempts:
            attempts.append(item_type)
        return
    if not completed:
        return
    counts = metrics["tool_call_counts"]
    counts[item_type] = counts.get(item_type, 0) + 1
    if item_type == _COMMAND_ITEM_TYPE:
        metrics["had_command_evidence"] = True


def _apply_usage(event: dict[str, object], metrics: ReviewerRunMetrics) -> None:
    """Fold a ``turn.completed`` event's ``usage`` block into *metrics*."""
    usage = event.get("usage")
    if not isinstance(usage, dict):
        return
    metrics["input_tokens"] = _as_int(usage.get("input_tokens"))
    metrics["cached_input_tokens"] = _as_int(usage.get("cached_input_tokens"))
    metrics["output_tokens"] = _as_int(usage.get("output_tokens"))
    # Wire key is ``reasoning_output_tokens``; the record field is
    # ``reasoning_tokens`` (the AC's own vocabulary).
    metrics["reasoning_tokens"] = _as_int(usage.get("reasoning_output_tokens"))


def _extract_terminal_error_message(stdout: str) -> str | None:
    """Return the last ``turn.failed`` event's ``error.message``, or ``None``.

    Sibling of :func:`_parse_codex_audit_events` sharing its tolerance
    contract: never raises, never logs, and degrades to ``None`` for a
    malformed, truncated, or entirely non-JSONL *stdout* — including the
    flag-rejection retry's non-``--json`` output, which has no event stream at
    all. The *last* ``turn.failed`` wins, matching the parser's
    "``terminal_event`` is the last recognized event" rule.

    Deliberately **not** folded into :class:`ReviewerRunMetrics` (#1836): that
    bag's documented invariant (R3, #1710) is that it is purely observational
    — no health, blocking, or gate decision reads any of it — and this value's
    entire purpose is to drive one (``_turn_errors._is_model_capacity_error`` ->
    retry-eligibility). A free function keeps audit telemetry and failure
    classification on the separate sides of the boundary the module already
    implies.
    """
    message: str | None = None
    for event in _iter_events(stdout):
        if event.get("type") != _TURN_FAILED:
            continue
        # Reset on every turn.failed, even a malformed one — otherwise a
        # later turn.failed with no usable error.message would silently fall
        # back to an earlier, superseded message instead of None (#1836
        # review finding).
        message = None
        error = event.get("error")
        if not isinstance(error, dict):
            continue
        raw = error.get("message")
        if isinstance(raw, str):
            message = raw
    return message


def _extract_failure_message(stdout: str) -> str | None:
    """The message codex gave for a failed turn, or ``None`` (#4171).

    :func:`_extract_terminal_error_message` when the stream carries one, else
    the top-level ``message`` of the last ``type: error`` event: codex prints
    an ``error`` event before its ``turn.failed``, and a stream cut off between
    the two still names the cause. Same tolerance contract: never raises,
    never logs.
    """
    terminal = _extract_terminal_error_message(stdout)
    if terminal is not None:
        return terminal
    message: str | None = None
    for event in _iter_events(stdout):
        if event.get("type") != _ERROR_EVENT:
            continue
        raw = event.get("message")
        message = raw if isinstance(raw, str) else None
    return message


def _parse_codex_audit_events(
    stdout: str, *, duration_seconds: float
) -> ReviewerRunMetrics:
    """Parse a ``codex exec --json`` JSONL stream into per-role run metrics.

    *duration_seconds* is passed straight through — the caller has already
    measured wall time from its single ``time.monotonic()`` pair, and this
    function never reads the clock itself.

    ``terminal_event`` records the ``type`` of the **last** recognized event:
    ``"turn.completed"`` / ``"turn.failed"`` on a healthy run, and something
    else (or ``None``) when the stream was cut off mid-run or was never JSONL
    at all. The caller inspects it; nothing here raises or logs on a
    malformed stream.
    """
    metrics = _empty_metrics(duration_seconds)
    for event in _iter_events(stdout):
        event_type = event.get("type")
        if not isinstance(event_type, str):
            continue
        metrics["terminal_event"] = event_type
        if event_type == _THREAD_STARTED:
            thread_id = event.get("thread_id")
            metrics["thread_id"] = thread_id if isinstance(thread_id, str) else None
        elif event_type in (_ITEM_STARTED, _ITEM_COMPLETED):
            _apply_item_event(event, metrics, completed=event_type == _ITEM_COMPLETED)
        elif event_type == _TURN_COMPLETED:
            _apply_usage(event, metrics)
    return metrics


# ``usage`` keys on a ``turn.completed`` event, in ``TurnUsage`` field order.
_USAGE_WIRE_KEYS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
)


def _sum_optional(left: int | None, right: int | None) -> int | None:
    """Add two optional counts; ``None`` only when both are ``None``."""
    if left is None:
        return right
    if right is None:
        return left
    return left + right


def _completed_usage_blocks(
    events: list[dict[str, object]],
) -> tuple[bool, list[dict[str, object]]]:
    """Return (any ``turn.completed`` seen, the dict ``usage`` blocks among them)."""
    seen_completed = False
    blocks: list[dict[str, object]] = []
    for event in events:
        if event.get("type") != _TURN_COMPLETED:
            continue
        seen_completed = True
        usage = event.get("usage")
        if isinstance(usage, dict):
            blocks.append(usage)
    return seen_completed, blocks


def _no_token_usage(metrics: ReviewerRunMetrics) -> bool:
    """True when *metrics* carries none of the four reported token fields (#3063).

    The one "usage absent" predicate, shared by the codex accumulator's notion
    (:attr:`~cw.models.usage.TurnUsage.absent`) and the Claude confirm lane.
    """
    return TurnUsage(
        input_tokens=metrics["input_tokens"],
        cached_input_tokens=metrics["cached_input_tokens"],
        cache_write_input_tokens=None,
        output_tokens=metrics["output_tokens"],
        reasoning_tokens=metrics["reasoning_tokens"],
    ).absent


def parse_turn_usage(stdout: str) -> TurnUsage | UsageUnavailable:
    """Parse the token usage of one codex turn from its ``--json`` stdout (#3063).

    A thin sibling of :func:`_parse_codex_audit_events` that reads only the
    ``turn.completed`` usage blocks. It deliberately does not reuse that
    parser: its item allowlist is reviewer-flavoured and would flag the
    ``file_change`` and ``mcp_tool_call`` items an IMPL or tracker-IO turn
    legitimately produces.

    Fields are summed across every ``turn.completed`` event, per field and
    ``None``-aware (``None`` only if every event's field is ``None``). That
    assumes ``usage`` is a per-turn total rather than a running total; the
    pinned codex-cli 0.167.0 capture has one event, so it does not discriminate.

    Returns :class:`UsageUnavailable` for an empty or non-JSONL stream, a
    stream with no dict ``usage``, a ``turn.failed``-only stream, or usage
    blocks whose four reported fields are all ``None``. Like its sibling it
    never raises and never logs: the caller owns the warning, because only it
    has the role and session to attribute one to.
    """
    events = _iter_events(stdout)
    seen_completed, blocks = _completed_usage_blocks(events)
    if blocks:
        totals: list[int | None] = [None] * len(_USAGE_WIRE_KEYS)
        for block in blocks:
            totals = [
                _sum_optional(total, _as_int(block.get(key)))
                for total, key in zip(totals, _USAGE_WIRE_KEYS, strict=True)
            ]
        usage = TurnUsage(*totals)
        if usage.absent:
            return UsageUnavailable(UsageUnavailableReason.USAGE_FIELDS_NULL)
        return usage
    if seen_completed:
        return UsageUnavailable(UsageUnavailableReason.NO_USAGE_BLOCK)
    if any(event.get("type") == _TURN_FAILED for event in events):
        return UsageUnavailable(UsageUnavailableReason.TURN_FAILED)
    if not events:
        return UsageUnavailable(UsageUnavailableReason.NO_OUTPUT)
    return UsageUnavailable(UsageUnavailableReason.NO_USAGE_BLOCK)
