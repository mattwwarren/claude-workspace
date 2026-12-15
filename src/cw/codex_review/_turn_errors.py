"""Classification of a failed codex turn, shared by every codex turn path.

The IMPL, PLAN and FINALIZE stage turns, the plan text turns, the review roles
and the fix loop all ask the same questions of a failed
:class:`~cw.codex_runner.CodexRunResult`: was it a provider capacity blip, and
what did codex say? The answers live here, apart from ``_roles``, so a stage
turn can classify without importing the review-role runner.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.codex_review._audit_events import _extract_terminal_error_message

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
