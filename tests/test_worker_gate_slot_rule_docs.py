"""Doc and executed-fence guards for the host gate slot.

Worker Execution Discipline rule 7, **Gate-slot busy exit**, is the single
definition of what a slotted gate call's exit 75 means. Every site that runs a
slotted test run cites it by that name, and none restates it. The monolith's
Mitigation 1 fence holds its gate job body in a heredoc (#4268): the body is
executed here, verbatim, with a failing command, and the whole launch fence is
executed indented, so a command's own failure and an indented copy each take
the disposition the prose gives them. The host slot comes from the job runner,
which sees the body's all-core test line.
"""

from __future__ import annotations

import re
import textwrap
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests._shared.guard_fences import load_guard_script_module
from tests._shared.step25_gates import (
    GATE_SLOT_SCRIPT,
    GateBed,
    fill_gate_fence,
    impl_gate_job_body,
    monolith_gate_fence,
    monolith_launch_fence,
)
from tests._shared.workflow_text import _cmd, _norm, _section_between

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Callable

pytestmark = pytest.mark.usefixtures("clean_gate_env")

_RULE_NAME = "Gate-slot busy exit"
_COMMANDS = Path(__file__).resolve().parents[1] / ".claude" / "commands"
_TICKET_REF = re.compile(r"#\d{3,}")

_GATE_SLOT = load_guard_script_module(GATE_SLOT_SCRIPT, "gate_slot")


def _paragraph(doc: str, opener: str) -> str:
    """The paragraph (or bullet) of *doc* that starts at *opener*."""
    start = doc.index(opener)
    stops = ["\n\n"]
    if opener.startswith(" "):
        stops.append("\n" + opener[: len(opener) - len(opener.lstrip())] + "- ")
    ends = [e for e in (doc.find(stop, start + 1) for stop in stops) if e != -1]
    return doc[start : min(ends)] if ends else doc[start:]


def _step7_slot() -> str:
    return _paragraph(_cmd("prep-pr.md"), "**Host gate slot.**")


def _finalize_4c1b_bullet() -> str:
    doc = _cmd("auto-dev-finalize.md")
    return _paragraph(doc, "   - **`host_slot: true` gate:**")


def _finalize_slot_paragraph() -> str:
    return _paragraph(
        _cmd("auto-dev-finalize.md"), "**Gate slot in Step 4c.5 and Step 4c.6.**"
    )


def _finalize_bound_pointer() -> str:
    return _paragraph(_cmd("auto-dev-finalize.md"), "**Gate slot.** The paragraph")


def _monolith_busy_paragraph() -> str:
    return _paragraph(_cmd("auto-dev.md"), "**Busy slot.**")


# --- Doc tests ----------------------------------------------------------------------


def test_rule_is_defined_only_in_auto_dev() -> None:
    definition = f"**{_RULE_NAME}.**"
    holders = [
        path.name
        for path in sorted(_COMMANDS.glob("*.md"))
        if definition in path.read_text(encoding="utf-8")
    ]
    assert holders == ["auto-dev.md"]


def test_every_site_cites_the_rule_by_name() -> None:
    sites = {
        "step 7": _step7_slot(),
        "4c.1b": _finalize_4c1b_bullet(),
        "4c.5/4c.6": _finalize_slot_paragraph(),
        "4c.6 pointer": _finalize_bound_pointer(),
        "monolith": _monolith_busy_paragraph(),
    }
    for site, text in sites.items():
        assert f"**{_RULE_NAME}**" in text, site


def test_every_runner_site_reads_the_rule_on_any_slot_line() -> None:
    """A bypass has no busy exit, so the printed line itself must reach the rule.

    The match is the whole phrase: ``CW_GATE_SLOT_BUSY`` holds the bare prefix.
    """
    sites = {
        "step 7": _step7_slot(),
        "4c.1b": _finalize_4c1b_bullet(),
        "4c.5/4c.6": _finalize_slot_paragraph(),
        "monolith": _monolith_busy_paragraph(),
    }
    for site, text in sites.items():
        assert "other `CW_GATE_SLOT_` line" in _norm(text), site
        assert "at any exit code" in _norm(text), site


def test_step7_re_issues_a_busy_exit_and_never_calls_it_not_run() -> None:
    text = _norm(_step7_slot())
    assert "re-issue the identical call" in text
    assert "never `gate_not_run`" in text
    assert "never a failed gate" in text
    assert "gate-run <gate-name>" in text
    assert "200000ms" in text
    assert "gate_timeout" not in text


def test_step7_slot_is_the_fallback_path_only() -> None:
    """A gate job waits for the slot itself; `gate-run` is the fallback's."""
    text = _norm(_step7_slot())
    assert "A gate job needs nothing here" in text
    assert "Only on the fallback path (point 4)" in text
    assert "re-capture `<started>`" not in text
    assert "timeout <" not in text


def test_step7_additions_avoid_the_pinned_phrases() -> None:
    text = _step7_slot()
    for forbidden in ("For each gate:", "**Headless:**", "ci-deferral", "ci-hold"):
        assert forbidden not in text


def test_4c1b_bullet_keeps_the_no_shell_wrapper_text() -> None:
    assert "timeout <" not in _finalize_4c1b_bullet()
    assert "gate-run <name>" in _finalize_4c1b_bullet()


def test_4c5_4c6_paragraph_and_pointer_avoid_pinned_phrases() -> None:
    assert "agent_block" not in _finalize_slot_paragraph()
    pointer = _finalize_bound_pointer()
    assert "unchanged" not in pointer
    assert "per-call foreground timeout" not in pointer


def test_finalize_slot_paragraph_sits_above_the_4c5_range() -> None:
    raw = _cmd("auto-dev-finalize.md", raw=True)
    slot = raw.index("**Gate slot in Step 4c.5 and Step 4c.6.**")
    assert slot < raw.index("<!-- el-begin: finalize.post-push-mergeability")
    assert slot > raw.index("`pr_number` and `head_sha` come from the verify JSON")


def test_new_prose_carries_no_ticket_number() -> None:
    for text in (
        _step7_slot(),
        _finalize_4c1b_bullet(),
        _finalize_slot_paragraph(),
        _finalize_bound_pointer(),
        _monolith_busy_paragraph(),
    ):
        assert _TICKET_REF.search(text) is None
    rule = _paragraph(_cmd("auto-dev.md"), f"7. **{_RULE_NAME}.**")
    assert _TICKET_REF.search(rule) is None


def test_untouched_stage_docs_do_not_mention_the_slot() -> None:
    for name in ("auto-dev-impl.md", "auto-dev-review.md"):
        assert "gate_slot" not in _cmd(name)
        assert "gate-run" not in _cmd(name)


def test_monolith_body_runs_the_command_with_no_slot_and_no_clock() -> None:
    """#4268: the job runner holds the slot; an inner slot would only see it busy."""
    body = monolith_gate_fence()
    assert "CW_TEST_CMD" in body
    assert 'bash -c "$TEST_CMD"' in body
    assert "gate_slot.py" not in body
    assert "SLOT" not in body
    assert "timeout " not in body
    # Terminator at column 0: an indented copy must fail closed.
    assert "\nCW_TEST_CMD\n" in body


@pytest.mark.parametrize("body", [impl_gate_job_body, monolith_gate_fence])
def test_the_runner_sees_an_all_core_test_line_in_each_body(
    body: Callable[[], str],
) -> None:
    filled = fill_gate_fence(body(), test_command="uv run pytest -n auto")
    assert _GATE_SLOT.uses_all_cores(filled)
    assert not _GATE_SLOT.uses_all_cores(fill_gate_fence(body(), test_command="true"))


def test_fill_gate_fence_fills_the_command_placeholder() -> None:
    assert fill_gate_fence("<command>", command="x") == "x"


# --- Executed monolith fence ----------------------------------------------------------


@pytest.fixture
def bed_and_repo(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> tuple[GateBed, Path]:
    """A bed plus a clone whose ``feature`` is one commit ahead of ``main``.

    Both are pushed, so step 1 of the fence sees a non-empty diff (otherwise it
    exits ``IMPL_FAILED: empty diff`` before step 3). ``$TMPWT`` is never
    pre-created: the fence's own ``git worktree add`` makes it.
    """
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    return bed, repo


def _run(
    bed: GateBed, repo: Path, test_command: str
) -> subprocess.CompletedProcess[str]:
    body = fill_gate_fence(monolith_gate_fence(), test_command=test_command)
    return bed.run(body, repo)


def test_the_commands_own_status_survives_the_fence(
    bed_and_repo: tuple[GateBed, Path],
) -> None:
    bed, repo = bed_and_repo
    # `pytest -n auto` are only arguments to the inner `bash -c`, so no test runs.
    result = _run(bed, repo, "bash -c 'exit 7' pytest -n auto")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "IMPL_FAILED: test exited 7" in result.stdout


def test_an_indented_copy_fails_closed_without_running_the_test(
    bed_and_repo: tuple[GateBed, Path], tmp_path: Path
) -> None:
    bed, repo = bed_and_repo
    marker = tmp_path / "ran"
    fence = fill_gate_fence(monolith_launch_fence(), test_command=f"touch {marker}")
    result = bed.run(textwrap.indent(fence, "   "), repo)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "syntax error" in result.stderr
    assert not marker.exists()


def test_the_section_helper_still_finds_the_discipline_section() -> None:
    section = _section_between(
        _cmd("auto-dev.md"), "## Worker Execution Discipline", "## Comment provenance"
    )
    assert f"7. **{_RULE_NAME}.**" in section


def test_finalize_probes_gate_run_before_the_first_slotted_gate() -> None:
    """A stale install without `gate-run` runs unslotted with a note, never parks."""
    text = (_COMMANDS / "auto-dev-finalize.md").read_text(encoding="utf-8")
    probe = '"$PREP_PR_STATE" gate-run --help >/dev/null 2>&1'
    assert text.count(probe) == 1
    assert "gate_slot_unavailable: prep_pr_state.py has no gate-run" in text
    line = next(ln for ln in text.splitlines() if probe in ln)
    assert "never park" in line


def test_4c5_4c6_paragraph_extends_the_stale_install_fallback() -> None:
    text = _norm(_finalize_slot_paragraph())
    assert "Step 4c.1b stale-install probe applies here too" in text
    assert "before the first slotted gate" in text
    assert "run that gate's `command` unslotted" in text
    assert "`gate_slot_unavailable` friction line" in text
    assert "never park" in text


def test_step7_states_the_stale_install_fallback() -> None:
    text = _norm(_step7_slot())
    assert '"$PREP_PR_STATE" gate-run --help >/dev/null 2>&1' in text
    assert "run that gate's `command` unslotted" in text
    assert (
        "gate_slot_unavailable: prep_pr_state.py has no gate-run (stale install)"
        in text
    )
    assert "never park" in text
