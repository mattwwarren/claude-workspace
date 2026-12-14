"""Doc-structure guards: /prep-pr Step 7 never backgrounds a quality gate.

#2251 fixed a finalize wedge: a raw Bash background call has no Stop-hook
``background_tasks`` tracking (#2157), so a headless DAEMON session that
re-issued an outrun gate with ``run_in_background: true`` never resumed. Step 7
now runs every gate as a gate job (#4267): a detached runner the session polls
in foreground calls, with no time limit and no backgrounding in either mode.
These guards pin that shape, the gate-pass skip and record order (#2758), and
the not-run block the finalize classifier promotes.
"""

from tests._shared.workflow_text import _cmd


def _step7_section() -> str:
    content = _cmd("prep-pr.md")
    start = content.index("## Step 7: Run Quality Gates")
    end = content.index("### Loop Control", start)
    return content[start:end]


_STAMP_CHECK_CALL = '"$PREP_PR_STATE" gate-pass check'
_STAMP_RECORD_CALL = '"$PREP_PR_STATE" gate-pass record'
_RECORD_ANCHOR = "**Recording a pass.**"
_GATE_JOBS_ANCHOR = "**Gate jobs, headless and interactive alike.**"


def _between(text: str, start_anchor: str, end_anchor: str) -> str:
    start = text.index(start_anchor)
    return text[start : text.index(end_anchor, start)]


def _check_paragraph() -> str:
    return _between(_step7_section(), "For each gate, first check", _GATE_JOBS_ANCHOR)


def _record_paragraph() -> str:
    section = _step7_section()
    return section[section.index(_RECORD_ANCHOR) :]


def _for_each_list() -> str:
    return _between(_step7_section(), "For each gate:", _RECORD_ANCHOR)


def test_prep_pr_step7_gate_pass_order() -> None:
    """Check first, then the job runner, then record only after the gate ran."""
    section = _step7_section()
    check = section.index(_STAMP_CHECK_CALL)
    jobs = section.index(_GATE_JOBS_ANCHOR)
    for_each = section.index("For each gate:")
    record = section.index(_STAMP_RECORD_CALL)
    assert check < jobs < for_each < record
    assert '"$PREP_PR_STATE" gate-timeout' not in section


def test_prep_pr_step7_gate_pass_paragraphs_never_background() -> None:
    """The skip path is a plain foreground call: no background, no poll."""
    for paragraph in (_check_paragraph(), _record_paragraph()):
        assert "run_in_background" not in paragraph
        assert "gate-elapsed" not in paragraph
    assert "do not pass the command" in _check_paragraph()
    assert "do not start its job" in _check_paragraph()


def test_prep_pr_step7_never_backgrounds_in_either_mode() -> None:
    section = _step7_section()
    assert "run_in_background" not in section
    assert "gate-elapsed" not in section
    assert "poll_ceiling_s" not in section
    assert "switch to background" not in section
    jobs = _between(section, _GATE_JOBS_ANCHOR, "**Host gate slot.**")
    assert "nothing here is ever backgrounded" in jobs
    assert "no time limit" in jobs
    assert "Worker Execution Discipline rule 8" in jobs


def test_prep_pr_step7_for_each_gate_runs_a_job_and_reads_done_only() -> None:
    steps = _for_each_list()
    for token in (
        "`python3 <GATE_JOB> run --name <gate-name>`",
        "at least 200000",
        "no shell `timeout` wrapper",
        "`CW_GATE_JOB_PENDING`",
        "The `CW_GATE_JOB_DONE` line is the only verdict",
        "A call that printed no DONE line has no verdict",
        "A `CW_GATE_JOB_STALE` line is not a verdict",
        "a second STALE in a row for the same gate",
    ):
        assert token in steps, token


def test_prep_pr_step7_not_run_block_names_the_finalize_promotion() -> None:
    """The not-run point emits a `gate_not_run` block the finalize classifier
    promotes from the facts, not from the block's shape."""
    point = _between(_for_each_list(), "3. **Not run.**", "4. **Fallback.**")
    for token in (
        "`CW_GATE_JOB_NOT_RUN`",
        "three errored calls in a row",
        "reason: gate_not_run",
        "Create-path gate-not-run classifier",
        'top-level `blocker.reason: "gate_not_run"`',
        "when the gate not being run is what stopped the run",
        "not from this block's shape",
        "Run no later gate and do not reach Step 8",
    ):
        assert token in point, token
    assert "gate_timeout" not in _step7_section()


def test_prep_pr_step7_fallback_is_bounded_and_unwrapped() -> None:
    point = _between(_for_each_list(), "4. **Fallback.**", "\n5. ")
    for token in (
        "empty `GATE_JOB=`",
        "`CW_GATE_JOB_ERROR ... job=none`",
        "tool `timeout` 600000 and no shell wrapper",
        "`gate_job_unavailable: <cause>`",
        "Never park for the absence itself",
        "is point 3",
    ):
        assert token in point, token
    assert "timeout <" not in _step7_section()


def test_prep_pr_step10_reads_gate_skips_before_clean() -> None:
    content = _cmd("prep-pr.md")
    step10 = _between(content, "## Step 10: Clean Up", "\n## ")
    status = step10.index('"$PREP_PR_STATE" status')
    assert status < step10.index('"$PREP_PR_STATE" clean')
    assert "gate_skips" in step10
