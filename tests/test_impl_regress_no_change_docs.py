"""Doc pin for the regress-that-ends-with-no-code-change report (#4052).

The section is report-only: it names how an IMPL run that a regress sent back
records that it changed no code, and it changes no gate.
"""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING

import pytest

from cw.models.operator_constraint import OPERATOR_CONSTRAIN_COMMAND
from tests._shared.git_repos import _clean_git_env, git_in
from tests._shared.skip_markers import requires_jq
from tests._shared.workflow_text import _bash_fences, _cmd, _norm, _section_between

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_HEADING = "### Regress that ends with no code change"
_REVIEW_TAG = "<!-- el: impl.regress-review-findings -->"
_NEXT_TAG = "<!-- el: impl.merge-conflict -->"
_SESSION = "sess-1"
_MODE_VAR = "CW_IMPL_ARRIVAL_MODE"
_NOT_COMPARABLE = "regress_no_code_change: unknown (arrival head not comparable)"
_FENCE = r"""
# Arrival run: after the plan-obligations command, before the branch-freshness merge.
# Completion run: after the final commit and push; only it prints a verdict.
# For completion, set CW_IMPL_ARRIVAL_MODE=completion in the same Bash call.
SID=$(jq -r '.session_id // empty' .claude/cw-context.json)
OLD=$(cut -d' ' -f1 .cw/arrival-head 2>/dev/null)
if [ "$CW_IMPL_ARRIVAL_MODE" != completion ]; then
  if [ -n "$SID" ] && [ "$OLD" != "$SID" ]; then
    printf '%s %s\n' "$SID" "$(git rev-parse HEAD)" > .cw/arrival-head
  fi
elif [ -n "$SID" ] && [ "$OLD" = "$SID" ]; then
  ARRIVAL=$(cut -s -d' ' -f2 .cw/arrival-head)
  RC=none
  if [ -n "$ARRIVAL" ]; then
    git diff --quiet "$ARRIVAL" HEAD
    RC=$?
  fi
  # Exit 0 means the tree is unchanged since arrival. A marker-only commit
  # counts as no code change.
  case $RC in
    0) echo "no code change" ;;
    1) echo "code changed" ;;
    *) echo "regress_no_code_change: unknown (arrival head not comparable)" ;;
  esac
else
  echo "regress_no_code_change: unknown (arrival head not recorded)"
fi""".removeprefix("\n")


def _raw_content() -> str:
    return _cmd("auto-dev-impl.md", raw=True)


def _raw_section() -> str:
    return _section_between(_raw_content(), _HEADING, _NEXT_TAG)


def _section() -> str:
    return _norm(_raw_section())


def _prose() -> str:
    """The section without its fence, so a fence comment cannot satisfy a pin."""
    return _norm(_raw_section().replace(_FENCE, ""))


def test_section_sits_inside_the_regress_review_findings_element() -> None:
    content = _raw_content()

    assert content.count(_HEADING) == 1
    assert content.index(_REVIEW_TAG) < content.index(_HEADING)
    assert content.index(_HEADING) < content.index(_NEXT_TAG)


def test_section_adds_no_element_tag() -> None:
    section = _raw_section()

    assert "<!-- el" not in section


def test_section_names_the_regress_key_and_the_arrival_file() -> None:
    section = _section()

    assert "queue_metadata.regressed_into_stage" in section
    assert ".cw/arrival-head" in section
    assert "<session_id> <sha>" in section
    assert "git rev-parse HEAD" in section
    assert "before the branch-freshness merge" in section


def test_section_names_the_comparison_and_the_marker_rule() -> None:
    section = _section()

    assert "git diff --quiet" in section
    assert "marker-only" in section
    assert "counts as no code change" in _prose()


def test_section_names_the_friction_line_and_its_unknown_form() -> None:
    section = _section()

    assert "regress_no_code_change: <reason>" in section
    assert "regress_no_code_change: unknown (arrival head not recorded)" in section
    assert "friction_highlights" in section
    assert "report only" in section


def test_prose_orders_the_two_runs_of_the_fence() -> None:
    prose = _prose()

    assert "Arrival run (the fence as written)" in prose
    assert (
        "after the operator-directions command and the plan-obligations command"
        " and its `{error}` exit, before the branch-freshness merge" in prose
    )
    assert "its first field differs from the current" in prose
    assert "Completion run: after" in prose
    assert "after the final commit and push" in prose
    assert "Only this run prints a verdict" in prose
    assert "With no arrival record, or one recorded by another" in prose


def test_arrival_run_follows_the_plan_obligations_command() -> None:
    content = _raw_content()
    prose = _prose()

    assert content.index("### Plan obligations") < content.index(_HEADING)
    assert prose.index("the plan-obligations command") < prose.index(
        "before the branch-freshness merge and any edit"
    )
    assert "the operator-directions command" in prose
    assert "first action of the stage" not in _section()


def test_prose_says_what_to_record_for_each_verdict() -> None:
    prose = _prose()

    assert "completion run printed `no code change`" in prose
    assert "write no such line" in prose
    assert "copy that line into" in prose
    assert "printed any `unknown` line" in prose


def test_prose_sets_completion_mode_in_the_same_bash_call() -> None:
    prose = _prose()

    assert f"`{_MODE_VAR}` selects the run" in prose
    assert "Only the value `completion` selects the completion run" in prose
    assert "unset or any other value is the arrival run" in prose
    assert f"Put the line `{_MODE_VAR}=completion` above the fence" in prose
    assert "in the same Bash call" in prose
    assert _NOT_COMPARABLE in prose


def test_section_names_the_reason_vocabulary() -> None:
    section = _section()

    for reason in (
        "already_satisfied",
        "not_binding",
        "conflicts_with_plan",
        "nothing_delivered",
    ):
        assert reason in section


def test_section_refuses_agent_authored_comments_as_direction() -> None:
    section = _section()

    assert "agent-authored" in section
    assert "carries no authority" in section
    assert OPERATOR_CONSTRAIN_COMMAND in section


def test_section_holds_exactly_the_one_required_fence() -> None:
    assert _bash_fences(_raw_section()) == [_FENCE]


@pytest.fixture
def worktree(make_git_repo: Callable[..., Path]) -> Path:
    repo = make_git_repo("wt")
    (repo / ".claude").mkdir()
    (repo / ".claude" / "cw-context.json").write_text(
        json.dumps({"session_id": _SESSION}), encoding="utf-8"
    )
    (repo / ".cw").mkdir()
    return repo


def _run_fence(
    repo: Path, mode: str | None = None, exported: dict[str, str] | None = None
) -> str:
    """Run the fence as its own shell.

    *mode* is assigned above the fence, as the doc prescribes; *exported* is the
    environment the worker already carries.
    """
    env = _clean_git_env()
    env.pop(_MODE_VAR, None)
    env.update(exported or {})
    body = _FENCE if mode is None else f"{_MODE_VAR}={mode}\n{_FENCE}"
    result = subprocess.run(
        ["bash", "-c", body],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@requires_jq
@pytest.mark.platform_sensitive
def test_fence_records_the_arrival_head_by_default(worktree: Path) -> None:
    head = git_in(worktree, "rev-parse", "HEAD")

    assert _run_fence(worktree) == ""
    recorded = (worktree / ".cw" / "arrival-head").read_text(encoding="utf-8")
    assert recorded == f"{_SESSION} {head}\n"


@requires_jq
@pytest.mark.platform_sensitive
@pytest.mark.parametrize(
    "exported",
    [{"MODE": "production"}, {"MODE": "completion"}, {_MODE_VAR: "production"}],
    ids=["unrelated-mode", "unrelated-mode-completion", "unknown-stage-value"],
)
def test_fence_captures_the_arrival_head_despite_other_values(
    worktree: Path, exported: dict[str, str]
) -> None:
    head = git_in(worktree, "rev-parse", "HEAD")

    assert _run_fence(worktree, exported=exported) == ""
    recorded = (worktree / ".cw" / "arrival-head").read_text(encoding="utf-8")
    assert recorded == f"{_SESSION} {head}\n"


@requires_jq
@pytest.mark.platform_sensitive
def test_completion_run_reports_no_code_change(worktree: Path) -> None:
    _run_fence(worktree)
    git_in(worktree, "commit", "--allow-empty", "-m", "marker only")

    assert _run_fence(worktree, "completion") == "no code change"


@requires_jq
@pytest.mark.platform_sensitive
def test_completion_run_reports_code_changed(worktree: Path) -> None:
    _run_fence(worktree)
    (worktree / "module.py").write_text("x = 1\n", encoding="utf-8")
    git_in(worktree, "add", "module.py")
    git_in(worktree, "commit", "-m", "change code")

    assert _run_fence(worktree, "completion") == "code changed"


@requires_jq
@pytest.mark.platform_sensitive
@pytest.mark.parametrize(
    "record",
    [f"{_SESSION} \n", f"{_SESSION}\n", f"{_SESSION} {'0' * 40}\n"],
    ids=["empty-sha", "no-sha-field", "unresolvable-sha"],
)
def test_completion_run_reports_an_uncomparable_sha_as_unknown(
    worktree: Path, record: str
) -> None:
    (worktree / ".cw" / "arrival-head").write_text(record, encoding="utf-8")

    assert _run_fence(worktree, "completion") == _NOT_COMPARABLE
