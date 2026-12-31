"""The one-session Claude round through the real subprocess runner (#4702).

A stub ``claude`` on ``PATH`` stands in for the binary: it proves the argv, the
stdin prompt and the envelope on stdout agree. The envelope is the captured one
with only its document replaced.
"""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING

import pytest

from cw.claude_review import RealClaudeRunner, run_claude_review
from cw.codex_plan._turn_io import TurnLog
from cw.codex_review import SessionRound
from cw.codex_review._session_prompt import FINDINGS_PATH
from cw.models import ClientConfig
from tests._claude_review_helpers import CAPTURED_REVIEW_ENVELOPE
from tests._codex_review_helpers import _task, exclude_cw_dir
from tests._tool_fakes import prepend_to_path, write_bin_stub

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.claude_review import ClaudeReviewRound

pytestmark = pytest.mark.integration

_CLEAN = f"""
import json, re, sys
schema = json.loads(sys.argv[sys.argv.index("--json-schema") + 1])
prompt = sys.stdin.read()
sha = re.search(r"^reviewed_sha: (\\S+)$", prompt, re.M).group(1)
roles = re.findall(r"^- ([^:\\n]+): \\.cw/review-roles/", prompt, re.M)
documents = [
    {{"reviewer_role": role, "status": "ok", "detail": "reviewed", "findings": []}}
    for role in roles
]
output = {{
    "reviewed_sha": sha,
    "documents": documents,
    "ticket_read_error": None,
    "posted_comment_ids": ["IC_1"],
    "post_failure_reason": None,
}}
assert set(output) == set(schema["properties"])
envelope = json.loads({CAPTURED_REVIEW_ENVELOPE!r})
envelope["result"] = json.dumps(output)
envelope["structured_output"] = output
print(json.dumps(envelope))
"""

_FAILS = """
import sys
sys.stderr.write("overloaded")
sys.exit(1)
"""


@pytest.fixture
def repo(make_worktree_with_change: Callable[..., Path]) -> Path:
    path = make_worktree_with_change(
        "wt-claude-real", filename="new.py", content="def broken():\n"
    )
    exclude_cw_dir(path)
    return path


def _run(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> tuple[ClaudeReviewRound, TurnLog]:
    stub = f"#!{sys.executable}\n{body}"
    prepend_to_path(monkeypatch, write_bin_stub(tmp_path, "claude", stub))
    client = ClientConfig(name="test", workspace_path=repo, default_branch="main")
    posts = TurnLog()
    round_ = run_claude_review(
        runner=RealClaudeRunner(),
        task=_task(),
        worktree=repo,
        default_branch="main",
        base_branch="main",
        base_ref=None,
        model=None,
        wall_clock_budget_seconds=None,
        session_id="confirm-real",
        session_round=SessionRound(client=client, task=_task(), posts=posts),
    )
    return round_, posts


def test_a_clean_round_returns_every_document(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    round_, posts = _run(repo, tmp_path, monkeypatch, _CLEAN)

    assert round_.result.blocker is None
    assert round_.backend_down is False
    assert round_.verdict is not None
    saved = json.loads((repo / FINDINGS_PATH).read_text(encoding="utf-8"))
    answered = [document["reviewer_role"] for document in saved["documents"]]
    assert [r.reviewer_role for r in round_.verdict.agents_run] == answered
    assert len(answered) > 1
    assert posts.ids == ["IC_1"]


def test_a_failing_binary_is_an_outage(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    round_, posts = _run(repo, tmp_path, monkeypatch, _FAILS)

    assert round_.backend_down is True
    assert round_.verdict is None
    assert round_.result.blocker is not None
    assert "codex_error" in round_.result.blocker.details
    assert posts.ids == []
