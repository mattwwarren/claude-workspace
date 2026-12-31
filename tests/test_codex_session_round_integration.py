"""The one-turn codex review round through the real subprocess runner (#4603).

A stub ``codex`` on ``PATH`` stands in for the binary: it proves the argv, the
stdin prompt and the ``-o`` file agree, and that a turn killed at its deadline
still leaves what it printed.
"""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING

import pytest
from cw.codex_review._session_prompt import FINDINGS_PATH
from cw.codex_review._session_round import run_session_round

from cw.codex_plan._turn_io import TurnLog
from cw.codex_review import SessionRound, _prepare_review_pass
from cw.codex_review._roles import _RoleBudget
from cw.codex_runner import RealCodexRunner
from cw.executor_diagnostics import diagnostics_bundle_dir
from cw.models import ClientConfig
from cw.read_only_guard import TurnOwner
from tests._codex_review_helpers import _task, exclude_cw_dir
from tests._tool_fakes import prepend_to_path, write_bin_stub

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.codex_review._shard_run import ShardedRun

pytestmark = pytest.mark.integration

_CLEAN = """
import json, re, sys
prompt = sys.stdin.read()
sha = re.search(r"^reviewed_sha: (\\S+)$", prompt, re.M).group(1)
roles = re.findall(r"^- ([^:\\n]+): \\.cw/review-roles/", prompt, re.M)
documents = [
    {"reviewer_role": role, "status": "ok", "detail": "reviewed", "findings": []}
    for role in roles
]
output = {
    "reviewed_sha": sha,
    "documents": documents,
    "ticket_read_error": None,
    "posted_comment_ids": ["IC_1"],
    "post_failure_reason": None,
}
with open(sys.argv[sys.argv.index("-o") + 1], "w") as handle:
    json.dump(output, handle)
"""

_HANGS = """
import sys, time
print('{"type":"thread.started","thread_id":"t-partial"}', flush=True)
time.sleep(60)
"""


@pytest.fixture
def repo(make_worktree_with_change: Callable[..., Path]) -> Path:
    path = make_worktree_with_change(
        "wt-round-real", filename="new.py", content="def broken():\n"
    )
    exclude_cw_dir(path)
    return path


def _run(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    *,
    session_id: str,
) -> tuple[ShardedRun, list[str]]:
    stub = f"#!{sys.executable}\n{body}"
    prepend_to_path(monkeypatch, write_bin_stub(tmp_path, "codex", stub))
    task = _task()
    prepared = _prepare_review_pass(
        task, repo, "main", config_branch="main", session_round=True
    )
    client = ClientConfig(name="test", workspace_path=repo, default_branch="main")
    run = run_session_round(
        prepared,
        session_round=SessionRound(client=client, task=task, posts=TurnLog()),
        runner=RealCodexRunner(),
        worktree=repo,
        model=None,
        reasoning_effort=None,
        wall_clock_budget_seconds=600,
        session_id=session_id,
        max_prompt_chars=None,
        owner=TurnOwner.for_task(task),
    )
    return run, prepared.roles


def test_a_clean_round_writes_the_findings_file(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, roles = _run(repo, tmp_path, monkeypatch, _CLEAN, session_id="s-real")

    assert run.failures == []
    assert [d.reviewer_role for d in run.documents] == roles
    saved = json.loads((repo / FINDINGS_PATH).read_text(encoding="utf-8"))
    assert saved["posted_comment_ids"] == ["IC_1"]


def test_a_killed_turn_keeps_what_it_printed(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The real budget floor is 30 s; the stub only needs a moment to print.
    monkeypatch.setattr(
        "cw.codex_review._session_round._role_budget",
        lambda _deadline: _RoleBudget(exhausted=False, timeout_seconds=3),
    )

    run, roles = _run(repo, tmp_path, monkeypatch, _HANGS, session_id="s-hang")

    assert [f.reason for f in run.failures] == ["codex_timeout"] * len(roles)
    (stream,) = diagnostics_bundle_dir("s-hang").glob("*-timeout-*-stream.jsonl")
    assert "t-partial" in stream.read_text(encoding="utf-8")
