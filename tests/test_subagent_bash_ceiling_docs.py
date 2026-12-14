"""Doc-guard tests for the subagent 180s foreground ceiling (#4064).

A subagent's foreground Bash call is moved to the background after 180s, whatever
``timeout`` it asked for. Headless finalize therefore runs and records the quality
gates in the main session (Step 4c.1b) before it spawns ``/prep-pr``, and the impl
and review prose stop delegating long gates to a subagent. These tests pin the
load-bearing phrases so a later edit cannot quietly drop the rule.
"""

from __future__ import annotations

import pytest

from tests._shared.workflow_text import (
    _REPO_ROOT,
    _appendix,
    _cmd,
    _norm,
    _section_between,
    _step4c2_section,
)

_CEILING_RULE_START = "## Worker Execution Discipline"
_CEILING_RULE_END = "\n2. WebFetch"
_STEP_4C1B_START = "#### Step 4c.1b"
_STEP_4C2_START = "#### Step 4c.2 —"
_PUSH_SITE_LABEL = "Step 4c.1b push"
_TABLE_ROW_START = "| S4c.1b pre-spawn quality gate"
_IMPL_CEILING_BULLET_START = "**Subagent ceiling:**"
_IMPL_CEILING_BULLET_END = "**Pre-completion merge guard (#2421):**"


def _repo_text(relpath: str) -> str:
    return (_REPO_ROOT / relpath).read_text(encoding="utf-8")


def _ceiling_paragraph() -> str:
    return _norm(
        _section_between(_cmd("auto-dev.md"), _CEILING_RULE_START, _CEILING_RULE_END)
    )


def _step_4c1b() -> str:
    return _norm(
        _section_between(
            _cmd("auto-dev-finalize.md"), _STEP_4C1B_START, _STEP_4C2_START
        )
    )


def test_worker_discipline_states_the_subagent_ceiling() -> None:
    paragraph = _ceiling_paragraph()
    for phrase in (
        "Subagent ceiling",
        "180s",
        "CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL",
        "subagentPromptCacheTtl",
        "not tested live",
    ):
        assert phrase in paragraph, phrase


def test_rule3_cutoff_exception_lists_the_4c1b_pre_spawn_gate_call() -> None:
    rule3 = _norm(
        _section_between(
            _cmd("auto-dev.md"),
            "3. Never background a pipeline-dependent Bash call",
            "\n4. Never run a bare `git stash`",
        )
    )
    assert "they run as gate jobs (rule 8)" in rule3
    assert "the Step 4c.1b pre-spawn gate call" in rule3
    assert "the Step 4c.6 reuse-path gate" in rule3
    assert "the Step 4c.5 gate" in rule3
    assert "the pushes of those sites" in rule3
    assert "one of four headless FINALIZE gate calls" not in rule3


def test_step_4c1b_sits_between_4c1_and_4c2() -> None:
    content = _cmd("auto-dev-finalize.md")
    assert content.index("#### Step 4c.1 —") < content.index(_STEP_4C1B_START)
    assert content.index(_STEP_4C1B_START) < content.index(_STEP_4C2_START)


def test_step_4c1b_carries_its_load_bearing_terms() -> None:
    section = _step_4c1b()
    for phrase in (
        "--headless",
        "IN_DISPATCH_WORKTREE=true",
        "detect-gates",
        "ci-deferral",
        "environment-mutating",
        "agent_block",
        "gate_not_run",
        "stage4b_pr_create",
        "Step 4c.1b: HEADLESS BLOCK",
        _PUSH_SITE_LABEL,
        "autofix",
    ):
        assert phrase in section, phrase
    assert "gate_timeout" not in section
    assert "gate-timeout" not in section


def test_step_4c1b_runs_its_steps_in_order() -> None:
    section = _step_4c1b()
    order = [
        "git-refresh",
        "detect-gates",
        "gate-pass check",
        "`python3 <GATE_JOB> run --name <name>`",
        "gate-pass record",
    ]
    positions = [section.index(term) for term in order]
    assert positions == sorted(positions)


_ITEM4_START = "Run the gate as a gate job"
_ITEM5_START = "5. **Not run.**"


def test_step_4c1b_gate_run_has_no_shell_timeout_wrapper() -> None:
    section = _step_4c1b()
    start = section.index(_ITEM4_START)
    item4 = section[start : section.index(_ITEM5_START)]
    assert "timeout <" not in item4
    assert "no shell `timeout` wrapper" in item4
    assert "Worker Execution Discipline rule 8" in item4
    assert "at least 200000" in item4
    assert "The `CW_GATE_JOB_DONE` line is the only verdict" in item4
    assert "failed gate (item 6)" in item4
    assert "Never background" in item4
    assert "foreground_ceiling_s" not in item4


def test_step_4c1b_not_run_emits_the_create_path_sentinel() -> None:
    section = _step_4c1b()
    item5 = section[section.index(_ITEM5_START) : section.index("6. ")]
    for token in (
        "`CW_GATE_JOB_NOT_RUN`",
        "three errored calls in a row",
        "Dirty tree wins",
        "do not spawn",
        "create-path `gate_not_run` sentinel",
    ):
        assert token in item5, token


def test_step_4c1b_push_not_run_keeps_local_commits() -> None:
    section = _step_4c1b()
    start = section.index("**A push not run.**")
    bullet = section[start : start + 800]
    assert "keep" in bullet
    assert "`gate_not_run`" in bullet
    assert _PUSH_SITE_LABEL in bullet


def test_step_4c1b_item4_requires_a_valid_stamp_for_the_tested_sha() -> None:
    section = _step_4c1b()
    start = section.index(_ITEM4_START)
    item4 = section[start : section.index(_ITEM5_START)]
    assert "Note `git rev-parse HEAD` before the gate" in item4
    assert "`recorded: true`" in item4
    assert "a `sha` equal to the noted `HEAD`" in item4
    assert "a non-zero exit" in item4
    assert "lacks `recorded`" in item4
    assert "a different `sha`" in item4
    assert "a changed `HEAD`" in item4
    assert "Do not spawn" in item4
    assert "when there is no JSON" in item4


@pytest.mark.parametrize(
    ("doc", "start", "end"),
    [
        ("prep-pr.md", "4. **Fallback.**", "5. If it **fails**"),
        (
            "prep-pr.md",
            "**Ship-it gates and pushes run as gate jobs",
            "**If a command file was found**",
        ),
        ("auto-dev.md", "**Fallback.** Only when the resolver", "**Push jobs**"),
    ],
    ids=["prep-pr-step7", "prep-pr-step8", "auto-dev-rule8"],
)
def test_fallback_path_treats_the_subagent_move_as_the_cut_off(
    doc: str, start: str, end: str
) -> None:
    """Without the job runner, the 180s move is a cut-off, never a wait."""
    section = _norm(_section_between(_cmd(doc), start, end))
    for phrase in (
        "In a subagent",
        "`Command was moved to the background ... after running for 180s`",
        "do not wait for or poll it",
        "stop the moved task if a tool for that is available",
        "`gate_not_run`",
    ):
        assert phrase in section, phrase


def test_step_4c2_names_the_subagent_ceiling() -> None:
    section = _norm(_step4c2_section())
    assert "Subagent ceiling" in section
    assert "gate-pass" in section
    assert "run no detected quality gate outside Step 7" in section
    assert "Step 8's project ship-it gate still runs" in section


def test_step_4c2_child_polls_gate_jobs_under_the_subagent_cut() -> None:
    raw = _step4c2_section()
    start = raw.index("**Gate jobs in the child (every mode):**")
    bullet = _norm(raw[start : raw.index("\n- ", start)])
    section = _norm(raw)
    for token in (
        "Worker Execution Discipline rule 8",
        "within 160s, under a subagent's 180s cut",
        "keep polling while a call prints `CW_GATE_JOB_PENDING`",
        "never return while a job you started is pending",
        "`run --job <id> --wait-only`",
    ):
        assert token in bullet, token
    assert "Step 7's headless timeout branch" not in section


def test_finalize_appendix_documents_the_4c1b_cut_and_push_sites() -> None:
    appendix = _norm(_appendix("finalize"))
    create_path = appendix[appendix.index("### Create path variant (#3380)") :]
    assert "Step 4c.1b" in create_path
    push_sites = appendix[appendix.index("**Push sites covered.**") :]
    assert _PUSH_SITE_LABEL in push_sites[:600]


def test_impl_gate_rows_may_be_not_run_for_the_ceiling() -> None:
    impl = _norm(_cmd("auto-dev-impl.md"))
    bullet = _section_between(
        impl, _norm(_IMPL_CEILING_BULLET_START), _norm(_IMPL_CEILING_BULLET_END)
    )
    assert "not_run (subagent ceiling)" in bullet
    assert "180s" in bullet
    assert "consumes an artifact a deferred gate produces" in bullet
    assert "coverage.xml" in bullet
    gate3 = impl[impl.index("**Test command exit code is 0:**") :]
    assert "not_run (subagent ceiling)" in gate3[: gate3.index("**Mypy/ruff clean")]
    assert "declared gate order" in gate3[: gate3.index("**Mypy/ruff clean")]
    completion = impl[impl.index("Hallucinating or paraphrasing") :]
    assert "not_run (subagent ceiling)" in completion[:600]
    mitigation = _norm(_cmd("auto-dev.md"))
    mitigation_2 = mitigation[mitigation.index("### Mitigation 2") :]
    assert "not_run (subagent ceiling)" in mitigation_2[:6000]


def test_reviewers_run_only_the_files_they_need() -> None:
    review = _norm(_cmd("auto-dev-review.md"))
    assert "never the full suite" in review
    assert "180s" in review
    reviewer = _norm(_repo_text(".claude/agents/test-reviewer.md"))
    assert "never the full suite" in reviewer
    assert "180s" in reviewer


def test_both_contract_tables_carry_the_4c1b_row() -> None:
    assert _TABLE_ROW_START in _cmd("auto-dev.md", raw=True)
    headless = _repo_text("docs/headless-contract.md")
    assert _TABLE_ROW_START in headless


def test_both_contract_tables_carry_the_4c1b_merge_conflict_row() -> None:
    row_start = "| S4c.1b pre-spawn git refresh"
    for text in (
        _cmd("auto-dev.md", raw=True),
        _repo_text("docs/headless-contract.md"),
    ):
        row = next(line for line in text.splitlines() if line.startswith(row_start))
        assert "merge conflict" in row
        assert "Step 4c.1b" in row
        assert '"agent_block"' in row
        assert '"stage4b_pr_create"' in row
        assert "`pr: null`" in row


def test_impl_and_fix_agents_run_gates_as_gate_jobs() -> None:
    impl = _norm(_cmd("auto-dev-impl.md"))
    assert (
        "Instruction to run every quality gate and every `git push` as a gate job"
        in impl
    )
    ceiling = _section_between(
        impl, _norm(_IMPL_CEILING_BULLET_START), _norm(_IMPL_CEILING_BULLET_END)
    )
    assert "gate job" in ceiling
    review = _norm(_cmd("auto-dev-review.md"))
    fix = review[
        review.index("### Step 3b: Fix Loop") : review.index(
            "3b. **Orchestrator fix gate**"
        )
    ]
    assert "as a gate job" in fix
    assert "`not_run (gate job): <line>`" in fix


def test_not_run_gate_job_rows_are_decided_by_the_main_session() -> None:
    mitigation = _norm(_cmd("auto-dev.md"))
    mitigation_2 = mitigation[mitigation.index("### Mitigation 2") :][:6000]
    assert "a row reading `not_run (gate job)`" in mitigation_2
    impl = _norm(_cmd("auto-dev-impl.md"))
    completion = impl[impl.index("Hallucinating or paraphrasing") :][:700]
    assert "`not_run (gate job)` is not a contradiction" in completion
    deferred = impl[impl.index("**Deferred gate rows.**") :][:600]
    assert "`not_run (gate job)`" in deferred
    assert "`<more_gate_lines>`" in deferred
