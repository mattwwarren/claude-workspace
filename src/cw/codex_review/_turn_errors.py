"""Classification of a failed codex turn, shared by every codex turn path.

The IMPL, PLAN and FINALIZE stage turns, the plan text turns, the review roles
and the fix loop all ask the same questions of a failed
:class:`~cw.codex_runner.CodexRunResult`: was it a provider capacity blip, and
what did codex say? The answers live here, apart from ``_roles``, so a stage
turn can classify without importing the review-role runner.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from cw.codex_review._audit_events import (
    _extract_failure_message,
    _extract_terminal_error_message,
)
from cw.codex_review._const import (
    CODEX_ERROR,
    CODEX_MODEL_CAPACITY,
    CODEX_USAGE_LIMIT,
)
from cw.stage_verification.posted_text import (
    OUTPUT_TAIL_CHARS,
    redact_and_cap,
    redacted_tail,
    withhold_secret_lines,
)

if TYPE_CHECKING:
    from cw.codex_runner import CodexRunResult

# The one phrase observed in a real provider-capacity refusal (#1836): codex
# exits 1 with a terminal turn.failed whose error.message reads "Selected model
# is at capacity. Please try a different model." Deliberately this single
# narrow substring and not a marker tuple ("rate limit", "overloaded", ...):
# the wording is codex/provider-controlled and unobserved beyond this one
# capture, and every phrase added here converts some class of permanent
# failure into an auto-retried one. A false negative is safe — the role parks
# as CODEX_ERROR, exactly today's behavior.
_MODEL_CAPACITY_MARKER = "at capacity"

# The phrase every codex-cli 0.177.1 usage-limit message carries (#4171):
# "You\u2019ve hit your usage limit." and its per-model and purchase-credits
# variants. Lowercase and apostrophe-free, so the curly U+2019 codex prints
# cannot defeat the match. Spend-cap, quota and workspace-credit wordings that
# lack it stay CODEX_ERROR on purpose.
_USAGE_LIMIT_MARKER = "hit your usage limit"

# The cap on the codex message posted in blocker details. One line of 500, so
# the longest observed usage-limit wording keeps its "try again at" time; the
# posted-text default of 120 per line would cut it off.
_MESSAGE_MAX_CHARS = 500


@dataclass(frozen=True)
class TurnFailure:
    """A classified failed codex turn: the blocker reason, details and retry flag."""

    reason: str
    details: str
    retry_eligible: bool


def _is_model_capacity_error(result: CodexRunResult) -> bool:
    """True when *result*'s terminal ``turn.failed`` reports a capacity blip.

    A narrow, false-negative-safe content sniff over a ``CodexRunResult`` that
    gates a *reason* reclassification rather than a retry of the invocation: a
    provider momentarily out of capacity is definitionally transient, so it
    must reach ``Blocker.retry_eligible`` as ``CODEX_MODEL_CAPACITY`` instead
    of parking the ticket as the generic, non-transient ``CODEX_ERROR``
    (#1836).

    Read strictly off the parsed JSONL stream's terminal ``error.message``,
    never off raw stdout or stderr: a reviewer document (or a log line) that
    merely mentions the phrase must not make a permanent failure look
    retry-eligible.

    Known blind spot, matching today's behavior rather than regressing it: a
    capacity failure surfacing only on ``_roles._run_codex_role``'s
    degrade-and-retry invocation — where the audit-flag rejection stripped
    ``--json``, so codex emits no event stream — is invisible to this sniff and
    falls back to ``CODEX_ERROR``. No code change covers that without a stderr
    sniff whose real wording nobody has captured.
    """
    if result.timed_out or result.returncode == 0:
        return False
    message = _extract_terminal_error_message(result.stdout)
    return message is not None and _MODEL_CAPACITY_MARKER in message.lower()


def _is_codex_usage_limit_error(result: CodexRunResult) -> bool:
    """True when *result* failed because the codex account hit its usage limit.

    Same shape as :func:`_is_model_capacity_error`: a non-zero, non-timed-out
    exit whose failure message (the terminal ``turn.failed``, else the last
    ``error`` event) carries :data:`_USAGE_LIMIT_MARKER`. Raw stdout and
    stderr are never searched, so an agent message quoting the phrase cannot
    hold the fleet (#4171).
    """
    if result.timed_out or result.returncode == 0:
        return False
    message = _extract_failure_message(result.stdout)
    return message is not None and _USAGE_LIMIT_MARKER in message.lower()


def _terminal_message_detail(stdout: str) -> str:
    """The postable form of codex's failure message in *stdout*, or ``""``.

    Secret-looking lines are withheld first, then the message is folded onto
    one line and redacted and capped at :data:`_MESSAGE_MAX_CHARS`, so it can
    ride in blocker details and a tracker comment (#4171).
    """
    message = _extract_failure_message(stdout)
    if message is None:
        return ""
    one_line = " ".join(withhold_secret_lines(message).split())
    return redact_and_cap(
        one_line, max_line_chars=_MESSAGE_MAX_CHARS, max_total_chars=_MESSAGE_MAX_CHARS
    )


def _with_message(text: str, message: str) -> str:
    """*text*, with ``: <message>`` appended when there is a message."""
    return f"{text}: {message}" if message else text


def _classify_turn_failure(result: CodexRunResult, *, label: str) -> TurnFailure | None:
    """Classify a failed stage turn (``None`` for a clean exit) (#4171).

    The order is usage limit, model capacity, then the generic
    ``codex_error``; each carries codex's own message in ``details``. *label*
    names the turn (``IMPL``, ``PLAN``, ``FINALIZE``) in the headline.
    """
    if result.returncode == 0 and not result.timed_out:
        return None
    message = _terminal_message_detail(result.stdout)
    if _is_codex_usage_limit_error(result):
        return TurnFailure(
            CODEX_USAGE_LIMIT,
            _with_message(f"the {label} turn hit a codex usage limit", message),
            retry_eligible=True,
        )
    if _is_model_capacity_error(result):
        return TurnFailure(
            CODEX_MODEL_CAPACITY,
            _with_message(f"the {label} turn hit a model capacity limit", message),
            retry_eligible=True,
        )
    headline = f"the {label} turn exited {result.returncode}"
    # Preserve PLAN's original 500-character allowance for a one-line cause.
    tail = (
        redacted_tail(result.stderr, max_line_chars=OUTPUT_TAIL_CHARS)
        if label == "PLAN"
        else redacted_tail(result.stderr)
    )
    if message:
        return TurnFailure(
            CODEX_ERROR, f"{headline}: {message}; stderr: {tail}", retry_eligible=False
        )
    return TurnFailure(CODEX_ERROR, f"{headline}: {tail}", retry_eligible=False)
