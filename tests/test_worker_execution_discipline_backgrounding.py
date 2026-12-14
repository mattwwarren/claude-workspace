"""Doc-structure guards for #2157: headless workers/orchestrator must never
background a pipeline-dependent Bash call and end their turn "waiting for the
notification" — there is no Stop-hook `background_tasks` tracking for a raw
Bash call the way there is for an Agent-tool subagent spawn, so that turn
never resumes.

Pins the Worker Execution Discipline broadening (binds the orchestrator's own
direct Bash calls, not only spawned-agent prompts), the two concrete gap
closures (Mitigation 1's gate test-command, Step 1g's tracker-comment post),
and the disambiguation sentence added to every existing Async-dispatch note.
"""

import re

import pytest

from tests._shared.step25_gates import impl_gate_job_fence, monolith_launch_fence
from tests._shared.workflow_text import _appendix, _cmd
from tests.test_auto_dev_preflight_resolutions import _after


def _worker_execution_discipline_section() -> str:
    content = _cmd("auto-dev.md")
    start = content.index("## Worker Execution Discipline")
    end = content.index("## Comment provenance rule")
    return content[start:end]


def test_worker_execution_discipline_binds_orchestrator_not_just_agent_prompts() -> (
    None
):
    """The section must state it also binds the orchestrator's own direct Bash
    calls, not only text injected into spawned-agent prompts — the #2157
    incidents both happened in orchestrator-run Bash calls (a gate test
    command, a tracker-comment post), which the pre-#2157 "every agent
    prompt" framing did not cover."""
    section = _worker_execution_discipline_section()
    assert "orchestrator's own direct Bash calls" in section


def test_worker_execution_discipline_forbids_backgrounding_pipeline_bash() -> None:
    """The section must forbid `run_in_background` / a harness-offered
    background continuation for any Bash call the pipeline depends on, and
    name the reason: no Stop-hook `background_tasks` tracking for a raw Bash
    call, unlike an Agent-tool subagent spawn."""
    section = _worker_execution_discipline_section()
    assert "run_in_background" in section
    assert "background continuation" in section
    assert "background_tasks" in section
    assert "Agent tool" in section or "Agent-tool" in section


def test_async_dispatch_notes_disambiguate_agent_tool_scope() -> None:
    """Every existing Async-dispatch note must be followed, within a bounded
    window, by a sentence scoping "ending the turn is safe" to Agent-tool
    subagent spawns only, pointing back at Worker Execution Discipline for
    the raw-Bash rule."""
    sites = [
        (_cmd("auto-dev-plan.md"), "**Async dispatch note (verified 2026-08-19).**"),
        (_cmd("auto-dev-impl.md"), "**Async dispatch note (verified 2026-08-19).**"),
        (
            _appendix("impl"),
            "## Async dispatch: why never to busy-wait on the impl agent",
        ),
        (_cmd("auto-dev-review.md"), "**Async dispatch note.**"),
        (
            _appendix("review"),
            "## Parent turns and subagent turns are not symmetric",
        ),
        (_cmd("auto-dev-finalize.md"), "Agent spawns are async unconditionally"),
    ]
    for content, anchor in sites:
        window = _after(content, anchor, span=1800)
        assert "Agent tool's subagent spawn only" in window, anchor
        assert "Worker Execution Discipline" in window, anchor


@pytest.mark.parametrize("doc", ["auto-dev.md", "auto-dev-impl.md"])
def test_gate_test_command_runs_in_a_gate_job_with_no_clock(doc: str) -> None:
    """#4268: Step 2.5 and Mitigation 1 launch their whole body as one gate job,
    and neither the launch nor the body wraps a command in a shell `timeout`."""
    fence = monolith_launch_fence() if doc == "auto-dev.md" else impl_gate_job_fence()
    assert 'run --name step25-gates --command "$GATE_BODY"' in fence
    assert re.search(r"\btimeout\s+\d", fence) is None
    assert "IMPL_FAILED" in fence


def test_finalize_gate_job_sites_are_named_in_rule_3() -> None:
    """Rule 3 names each headless FINALIZE gate and push site that runs as a
    gate job, so none of them has a cut-off to classify."""
    from tests._shared.workflow_text import _norm

    section = _norm(_worker_execution_discipline_section())
    for token in (
        "they run as gate jobs (rule 8)",
        "create-path `/prep-pr` Step 7 quality gate",
        "create-path `/prep-pr` Step 8 `ship-it` pre-PR gate",
        "the Step 4c.1b pre-spawn gate call",
        "the Step 4c.5 gate",
        "Step 4c.6 reuse-path gate",
        "the pushes of those sites",
        "whether the `/prep-pr` child runs it or this session reruns it",
        "is not run (`gate_not_run`), never a failed gate",
    ):
        assert token in section, token
    assert "The exception covers no other call" not in section


def test_step4c5_failed_and_not_run_gates_both_revert() -> None:
    """A Step 4c.5 gate that runs and fails parks `merge_conflict_post_push`;
    one that is not run parks `gate_not_run`; both revert the merge attempt."""
    from tests._shared.workflow_text import _norm

    section = _norm(_worker_execution_discipline_section())
    assert (
        "a gate there that runs and fails still reverts the merge attempt and"
        " parks `merge_conflict_post_push`, while a gate there that is not run"
        " reverts the merge attempt and parks `gate_not_run`"
    ) in section


def test_rule_8_defines_gate_jobs() -> None:
    from tests._shared.workflow_text import _norm

    section = _norm(_worker_execution_discipline_section())
    start = section.index("8. **Gate jobs.**")
    rule8 = section[start:]
    for token in (
        "You still never use `run_in_background` or the Monitor tool",
        "at least 200000",
        "the only verdict",
        "`CW_GATE_JOB_PENDING`",
        "`CW_GATE_JOB_NOT_RUN gate=<name> lost=3`",
        "`CW_GATE_JOB_STALE job=<id>",
        "`gate_job_unavailable: <cause>`",
        "`pgrep -a -g <pgid>`",
        "`kill -TERM -- -<pgid>`",
    ):
        assert token in rule8, token


def test_plan_step1g_tracker_post_never_backgrounds() -> None:
    """auto-dev-plan.md's Step 1g tracker-comment-post instructions must
    include the same foreground/timeout/no-backgrounding language."""
    content = _cmd("auto-dev-plan.md")
    window = _after(content, "**THEN** post the same plan as a comment", span=1200)
    assert "timeout" in window
    assert "never" in window.lower()
    assert "background" in window.lower()


def _rule_7() -> str:
    from tests._shared.workflow_text import _norm

    section = _norm(_worker_execution_discipline_section())
    start = section.index("7. **Gate-slot busy exit.**")
    end = section.find("`auto-dev-review.md`'s Step 3a", start)
    return section[start:] if end == -1 else section[start:end]


def test_rule_7_follows_rule_6_and_defines_the_busy_exit() -> None:
    """The slot's busy exit is one named rule, after rule 6, cited by its sites."""
    from tests._shared.workflow_text import _norm

    section = _norm(_worker_execution_discipline_section())
    assert section.index("5. Never wait in a `while`") < section.index(
        "6. Never improvise a Bash command"
    )
    assert section.index("6. Never improvise a Bash command") < section.index(
        "7. **Gate-slot busy exit.**"
    )
    rule = _rule_7()
    assert "Exit 75 **with** a `CW_GATE_SLOT_BUSY` line" in rule
    assert "200000ms" in rule
    assert "`<N>` of at least 200" in rule
    assert "gate_slot_wait: <name>" in rule
    assert "gate_slot_bypassed: <name>" in rule
    assert "CW_GATE_SLOT_BYPASSED" in rule
    assert "CW_GATE_SLOT_ORPHANED" in rule


def test_step4c5_busy_exit_is_not_a_gate_failure() -> None:
    """Rule 7 overrides rule 3's Step 4c.5 sentence for a busy exit only."""
    from tests._shared.workflow_text import _cmd, _norm

    rule = _rule_7()
    assert "overrides rule 3's Step 4c.5 sentence, for a busy exit only" in rule
    assert "reverts nothing and parks nothing" in rule
    finalize = _norm(_cmd("auto-dev-finalize.md"))
    start = finalize.index("**Gate slot in Step 4c.5 and Step 4c.6.**")
    assert "no `git reset --hard`, no park" in finalize[start : start + 1500]
