"""Codex usage-limit turn results for the #4171 tests.

The stream is the hand-authored ``usage_limit_turn_failed.jsonl`` fixture (its
wording comes from the codex-cli 0.177.1 binary), read through
:func:`codex_audit_fixture`, with the message optionally substituted. No test
module builds its own usage-limit stream.
"""

from __future__ import annotations

import json

from cw.codex_runner import CodexRunResult
from tests._review_convergence_helpers import codex_audit_fixture

USAGE_LIMIT_FIXTURE = "usage_limit_turn_failed.jsonl"
#: The fixture's message, escaped so this source holds no curly quote.
USAGE_LIMIT_MESSAGE = "You\u2019ve hit your usage limit. Try again at 3:05 PM."


def usage_limit_stdout(message: str = USAGE_LIMIT_MESSAGE) -> str:
    """The fixture stream with *message* in both its ``error`` events."""
    text = codex_audit_fixture(USAGE_LIMIT_FIXTURE)
    fixture_value = json.dumps(USAGE_LIMIT_MESSAGE)
    return text.replace(fixture_value, json.dumps(message))


def usage_limit_result(message: str = USAGE_LIMIT_MESSAGE) -> CodexRunResult:
    """A failed codex turn (exit 1, empty stderr) that hit the usage limit."""
    return CodexRunResult(1, usage_limit_stdout(message), "")
