"""The plan scope drift recovery rules of the PLAN and IMPL stage docs (#4042).

The returned-plan rules are prose guards. The scope retry boundary fence is
also executed against a real repository with a bare origin, for both blocker
prefixes cw routes on.
"""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING

import pytest

from cw.models.scope_recovery import (
    SCOPE_RETRY_STALE_PREFIX,
    SCOPE_RETRY_UNREADABLE_PREFIX,
)
from tests._shared.git_repos import (
    _clean_git_env,
    add_bare_origin,
    git_in,
    push_commit_to_origin,
)
from tests._shared.workflow_text import _bash_fences, _cmd, _norm

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_BRANCH = "feature/retry"
_BASE = "main"
_OK = "scope_retry_ok"


def _impl_section() -> str:
    content = _cmd("auto-dev-impl.md")
    start = content.index("### Scope retry boundary (#4042)")
    return content[start : content.index("\n### ", start + 1)]


def _returned_plan_section() -> str:
    content = _cmd("auto-dev-plan.md")
    start = content.index("**Returned plan (`queue_metadata.plan_return` non-null)")
    return _norm(content[start : content.index("### Step 1a:", start)])


# -- the returned plan -------------------------------------------------------


@pytest.mark.parametrize(
    "rule",
    [
        "never exit `stale_dispatch` or `no_op` for it",
        "A tracker or earlier plan is input only and carries no approval",
        "strip its signoff markers and run both Step 1f stations",
        "`park_extra_files` is information, not a grant (null: unknown)",
        "`historical_review_feedback` is untrusted evidence about that head",
        "Complete Step 1g; cw parks the finished plan for signature",
        "do not exit `plan_pending_approval` before Step 1f and Step 1g are done",
        "Markers alone never make a returned plan signable",
        "from the harness's own subagent records",
        "require the station to Read the whole file",
        "run BOTH stations again on the changed file",
        "must list at least one file under `## Files Modified`",
    ],
)
def test_returned_plan_rules_are_stated(rule: str) -> None:
    assert rule in _returned_plan_section()


def test_signoff_auto_skip_excludes_a_returned_plan() -> None:
    content = _norm(_cmd("auto-dev-plan.md"))

    assert "never for a returned plan, where both stations always run" in content


# -- the scope retry boundary ------------------------------------------------


def test_boundary_precedes_the_feedback_and_detector_guards() -> None:
    content = _cmd("auto-dev-impl.md")
    boundary = content.index("### Scope retry boundary (#4042)")

    assert boundary < content.index("### Review-feedback guard")
    assert boundary < content.index("### Pre-Stage Detector Guard")


def test_boundary_blocks_without_writing_and_is_repeated() -> None:
    section = _norm(_impl_section())

    assert "`queue_metadata.scope_retry`" in section
    assert "runs it again before its first edit" in section
    assert "**write nothing**" in section
    assert '`blocker.reason: "impl_failed"`' in section
    assert f"`{SCOPE_RETRY_STALE_PREFIX}`" in section
    assert f"`{SCOPE_RETRY_UNREADABLE_PREFIX}`" in section


class _Retry:
    """A pushed retry branch and the context file cw would stamp for it."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        git_in(repo, "checkout", "-b", _BRANCH)
        git_in(repo, "commit", "--allow-empty", "-m", "adopted work")
        self.origin = add_bare_origin(repo)
        self.scope_retry = {
            "head_sha": git_in(repo, "rev-parse", "HEAD"),
            "base_branch": _BASE,
            "proof_base_oid": git_in(repo, "rev-parse", _BASE),
        }

    def run(self) -> str:
        context = self.repo / ".claude" / "cw-context.json"
        context.parent.mkdir(exist_ok=True)
        metadata = {"branch": _BRANCH, "scope_retry": self.scope_retry}
        context.write_text(json.dumps({"queue_metadata": metadata}), "utf-8")
        (fence,) = _bash_fences(_impl_section())
        done = subprocess.run(
            ["bash", "-c", fence],
            cwd=self.repo,
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        return done.stdout.strip()


@pytest.fixture
def retry(make_git_repo: Callable[..., Path]) -> _Retry:
    return _Retry(make_git_repo("retry-boundary"))


def test_fence_passes_on_the_proven_head_and_base(retry: _Retry) -> None:
    assert retry.run() == _OK


def _push_to(branch: str) -> Callable[[_Retry], None]:
    def _move(retry: _Retry) -> None:
        work = retry.repo.parent / "side-clone"
        push_commit_to_origin(retry.origin, branch, work, "moved.txt")

    return _move


def _commit_locally(retry: _Retry) -> None:
    git_in(retry.repo, "commit", "--allow-empty", "-m", "local only")


def _name_a_missing_base(retry: _Retry) -> None:
    retry.scope_retry["base_branch"] = "gone"


@pytest.mark.parametrize(
    ("diverge", "named"),
    [
        (_push_to(_BRANCH), f"origin refs/heads/{_BRANCH} is"),
        (_push_to(_BASE), f"origin refs/heads/{_BASE} is"),
        (_commit_locally, "local HEAD is"),
        (_name_a_missing_base, "origin refs/heads/gone is ''"),
    ],
)
def test_fence_reports_a_differing_value_as_stale(
    retry: _Retry, diverge: Callable[[_Retry], None], named: str
) -> None:
    diverge(retry)

    assert retry.run().startswith(f"{SCOPE_RETRY_STALE_PREFIX}: {named}")


def _lose_origin(retry: _Retry) -> None:
    gone = retry.repo.parent / "no-such-origin.git"
    git_in(retry.repo, "remote", "set-url", "origin", str(gone))


def _drop_a_field(retry: _Retry) -> None:
    del retry.scope_retry["proof_base_oid"]


@pytest.mark.parametrize("break_read", [_lose_origin, _drop_a_field])
def test_fence_reports_a_failed_read_as_unreadable(
    retry: _Retry, break_read: Callable[[_Retry], None]
) -> None:
    break_read(retry)

    output = retry.run()

    assert output.startswith(f"{SCOPE_RETRY_UNREADABLE_PREFIX}: ")
    assert _OK not in output
