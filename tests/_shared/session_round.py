"""Builders for the one-session review round of either harness (#4603, #4702).

Plain functions, no fixtures. A session turn's reply is computed from its own
prompt: the reviewed sha and the role lines are parsed out of the stdin, so a
test names only the documents it cares about.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from cw.claude_review import ClaudeRunResult
from cw.codex_runner import CodexRunResult
from tests._claude_review_helpers import review_envelope
from tests._tool_fakes import stdin_contains

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

_ROLE_LINE = re.compile(
    r"^- (?P<role>[^:\n]+): (?P<path>\.cw/review-roles/\S+)$", re.MULTILINE
)
_SHA_LINE = re.compile(r"^reviewed_sha: (?P<sha>\S+)$", re.MULTILINE)

#: The opening words of the session prompt, and of no other codex prompt.
is_session_turn = stdin_contains("You run one code review round")


def session_doc(
    role: str,
    *findings: Mapping[str, object],
    status: str = "ok",
    detail: str = "reviewed",
) -> dict[str, Any]:
    """One reviewer document as the session returns it."""
    return {
        "reviewer_role": role,
        "status": status,
        "detail": detail,
        "findings": [dict(finding) for finding in findings],
    }


def turn_output(
    sha: str,
    documents: Sequence[object],
    *,
    ticket_read_error: str | None = None,
    posted: Sequence[str] = ("IC_1",),
    post_failure: str | None = None,
) -> str:
    """The ``-o`` content of one session turn."""
    return json.dumps(
        {
            "reviewed_sha": sha,
            "documents": list(documents),
            "ticket_read_error": ticket_read_error,
            "posted_comment_ids": list(posted),
            "post_failure_reason": post_failure,
        }
    )


def prompt_roles(stdin: object) -> dict[str, str]:
    """Role name to role-file path, from the prompt's reviewer lines."""
    return {m["role"]: m["path"] for m in _ROLE_LINE.finditer(str(stdin))}


def prompt_sha(stdin: object) -> str:
    """The commit the prompt says is under review."""
    match = _SHA_LINE.search(str(stdin))
    assert match is not None, "the session prompt names the reviewed sha"
    return match["sha"]


def answer_session_turn(
    docs_by_role: Mapping[str, Mapping[str, object] | None] | None = None,
    *,
    stdout: str = "",
    sha: str | None = None,
    **output: Any,
) -> Callable[[list[str], str | None], CodexRunResult]:
    """A ``ScriptedCodexRunner`` reply: a clean document per role in the prompt.

    *docs_by_role* replaces a role's document; ``None`` leaves the role out.
    """

    def _reply(_argv: list[str], stdin: str | None) -> CodexRunResult:
        documents = _documents(stdin, docs_by_role)
        content = turn_output(sha or prompt_sha(stdin), documents, **output)
        return CodexRunResult(0, stdout, "", output_file_content=content)

    return _reply


def _documents(
    stdin: object, docs_by_role: Mapping[str, Mapping[str, object] | None] | None
) -> list[object]:
    """A document per role of the prompt: the given one, else a clean one."""
    given = dict(docs_by_role or {})
    return [
        given.get(role, session_doc(role))
        for role in prompt_roles(stdin)
        if given.get(role, {}) is not None
    ]


class SessionClaudeRunner:
    """A ``ClaudeRunner`` that answers a one-session round from its own prompt.

    The answer rides in the captured review envelope. *docs_by_role* replaces a
    role's document (``None`` leaves the role out), *raw_result* replaces the
    whole process result, and *side_effect* runs against the worktree during the
    call. *posted*, *post_failure* and *ticket_read_error* are the answer's own
    fields.
    """

    def __init__(
        self,
        docs_by_role: Mapping[str, Mapping[str, object] | None] | None = None,
        *,
        sha: str | None = None,
        ticket_read_error: str | None = None,
        posted: Sequence[str] = ("IC_1",),
        post_failure: str | None = None,
        returncode: int = 0,
        raw_result: ClaudeRunResult | None = None,
        side_effect: Callable[[Path], None] | None = None,
    ) -> None:
        self._docs_by_role = docs_by_role
        self._sha = sha
        self._report: dict[str, Any] = {
            "ticket_read_error": ticket_read_error,
            "posted": posted,
            "post_failure": post_failure,
        }
        self._returncode = returncode
        self._raw_result = raw_result
        self._side_effect = side_effect
        self.argvs: list[list[str]] = []
        self.stdins: list[str] = []
        self.timeouts: list[int | None] = []

    def run(
        self,
        worktree: Path,
        argv: list[str],
        timeout_seconds: int | None,
        *,
        stdin: str,
    ) -> ClaudeRunResult:
        assert is_session_turn([], stdin), "a one-session round sends its own prompt"
        self.argvs.append(list(argv))
        self.stdins.append(stdin)
        self.timeouts.append(timeout_seconds)
        if self._side_effect is not None:
            self._side_effect(worktree)
        if self._raw_result is not None:
            return self._raw_result
        documents = _documents(stdin, self._docs_by_role)
        answer = turn_output(self._sha or prompt_sha(stdin), documents, **self._report)
        return ClaudeRunResult(self._returncode, review_envelope(answer), "")
