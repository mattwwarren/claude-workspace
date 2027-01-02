"""Builders for the one-session review round of either harness (#4603, #4702).

Plain functions, no fixtures. A session turn's reply is computed from its own
prompt: the reviewed sha and the role lines are parsed out of the stdin, so a
test names only the documents it cares about.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cw.claude_review import ClaudeRunResult
from cw.codex_review._session_round import SessionRoundDocument
from cw.codex_runner import CodexRunResult
from cw.openai_strict_schema import to_openai_strict_schema
from tests._claude_review_helpers import review_envelope
from tests._shared.workflow_text import _skill
from tests._tool_fakes import stdin_contains

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from typing import BinaryIO

_ROLE_LINE = re.compile(
    r"^- (?P<role>[^:\n]+): (?P<path>\.cw/review-roles/\S+)$", re.MULTILINE
)
_SHA_LINE = re.compile(r"^reviewed_sha: (?P<sha>\S+)$", re.MULTILINE)

#: The opening words of the session prompt, and of no other codex prompt.
is_session_turn = stdin_contains("You run one code review round")


SKILL = "cw-stage-review"
POSTING = "references/posting.md"


def put_skill(directory: Path, stamp: str) -> None:
    """A distinct valid pair with equal-length variants for replacement tests."""
    (directory / "references").mkdir(parents=True, exist_ok=True)
    for name in ("SKILL.md", POSTING):
        text = _skill(f"{SKILL}/{name}")
        (directory / name).write_text(
            text.replace("## ", f"{stamp}\n## ", 1), encoding="utf-8"
        )


def replace_during_read(
    monkeypatch: pytest.MonkeyPatch, root: Path, asset: str = "."
) -> list[str]:
    """Retarget the installed symlink or replace one open file after the first read."""
    from cw import stage_skill

    home = root / "test home"
    monkeypatch.setenv("HOME", str(home))
    link = home / ".claude/skills" / SKILL
    link.parent.mkdir(parents=True, exist_ok=True)
    old, new = root / "old tree", root / "new tree"
    put_skill(old, "OLD")
    put_skill(new, "NEW")
    link.symlink_to(old)
    original = stage_skill._read
    fired: list[str] = []

    def read(stream: BinaryIO) -> bytes:
        data = original(stream)
        if not fired:
            assert Path(stream.name).name == "SKILL.md"
            if asset == ".":
                swap = home / "swap"
                swap.symlink_to(new)
                swap.replace(link)
            else:
                (new / asset).replace(old / asset)
            fired.append(asset)
        return data

    monkeypatch.setattr(stage_skill, "_read", read)
    return fired


@dataclass(frozen=True)
class Delivery:
    argv: list[str]
    stdin: str
    schema: bytes
    files: dict[str, bytes]


def capture(worktree: Path, argv: list[str], stdin: str) -> Delivery:
    """Read transient inputs while the runner still owns them."""
    if "--json-schema" in argv:
        schema = argv[argv.index("--json-schema") + 1].encode()
    else:
        schema = Path(argv[argv.index("--output-schema") + 1]).read_bytes()
    files = {
        path.relative_to(worktree).as_posix(): path.read_bytes()
        for path in (worktree / ".cw/review-roles").iterdir()
    }
    return Delivery(list(argv), stdin, schema, files)


def assert_transport(codex: Delivery, claude: Delivery) -> None:
    """Only known transport differences can accompany the delivered instructions."""
    codex_args = codex.argv.copy()
    for flag in ("--output-schema", "-o"):
        codex_args[codex_args.index(flag) + 1] = "<path>"
    assert codex_args == [
        "codex",
        "exec",
        "--json",
        "--ephemeral",
        "--output-schema",
        "<path>",
        "-o",
        "<path>",
    ]
    claude_args = claude.argv.copy()
    if "--model" in claude_args:
        assert claude_args[-2] == "--model"
        del claude_args[-2:]
    assert claude_args == [
        "claude",
        "-p",
        "--output-format",
        "json",
        "--json-schema",
        claude.schema.decode(),
        "--no-session-persistence",
    ]
    schema = SessionRoundDocument.model_json_schema()
    assert json.loads(claude.schema) == schema
    assert json.loads(codex.schema) == to_openai_strict_schema(schema)
    assert set(schema["properties"]) == {
        "reviewed_sha",
        "documents",
        "ticket_read_error",
        "posted_comment_ids",
        "post_failure_reason",
    }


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
        self.deliveries: list[Delivery] = []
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
        self.deliveries.append(capture(worktree, argv, stdin))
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
