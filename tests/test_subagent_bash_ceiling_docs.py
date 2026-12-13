"""Doc-guard tests for the subagent 180s foreground ceiling (#4064).

A subagent's foreground Bash call is moved to the background after 180s, whatever
``timeout`` it asked for. Headless finalize therefore runs and records the quality
gates in the main session (Step 4c.1b) before it spawns ``/prep-pr``, and the impl
and review prose stop delegating long gates to a subagent. These tests pin the
load-bearing phrases so a later edit cannot quietly drop the rule.
"""

from __future__ import annotations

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
_PREP_PR_WINDOW_START = "**If the foreground call itself times out"
_PREP_PR_WINDOW_END = "**Interactive (no `--headless`)"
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
    assert "one of four headless FINALIZE gate calls" in rule3
    assert "the Step 4c.1b pre-spawn gate call" in rule3
    assert "the Step 4c.6 reuse-path gate" in rule3
    assert "a Step 4c.5 gate that does not pass" in rule3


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
        "gate_timeout",
        "stage4b_pr_create",
        "Step 4c.1b: HEADLESS BLOCK",
        _PUSH_SITE_LABEL,
        "autofix",
    ):
        assert phrase in section, phrase


def test_step_4c1b_runs_its_steps_in_order() -> None:
    section = _step_4c1b()
    order = [
        "git-refresh",
        "detect-gates",
        "gate-pass check",
        "gate-timeout",
        "gate-pass record",
    ]
    positions = [section.index(term) for term in order]
    assert positions == sorted(positions)


def test_step_4c1b_gate_run_has_no_shell_timeout_wrapper() -> None:
    section = _step_4c1b()
    start = section.index("Run `<command>` verbatim")
    item4 = section[start : section.index("5. **Cut off at the ceiling.**")]
    assert "timeout <" not in item4
    assert "no shell `timeout` wrapper" in item4
    assert "Worker Execution Discipline rule 1" in item4
    assert "foreground_ceiling_s * 1000" in item4
    assert "failed gate (item 6)" in item4
    assert "Never background" in item4


def test_step_4c1b_item4_requires_a_valid_stamp_for_the_tested_sha() -> None:
    section = _step_4c1b()
    start = section.index("Run `<command>` verbatim")
    item4 = section[start : section.index("5. **Cut off at the ceiling.**")]
    assert "Note `git rev-parse HEAD` before the gate" in item4
    assert "`recorded: true`" in item4
    assert "a `sha` equal to the noted `HEAD`" in item4
    assert "a non-zero exit" in item4
    assert "lacks `recorded`" in item4
    assert "a different `sha`" in item4
    assert "a changed `HEAD`" in item4
    assert "Do not spawn" in item4
    assert "when there is no JSON" in item4


def test_step_4c2_names_the_subagent_ceiling() -> None:
    section = _norm(_step4c2_section())
    assert "Subagent ceiling" in section
    assert "gate-pass" in section
    assert "run no detected quality gate outside Step 7" in section
    assert "Step 8's project ship-it gate still runs" in section


def test_prep_pr_headless_window_names_the_180s_cut() -> None:
    content = _norm(_cmd("prep-pr.md"))
    start = content.index(_norm(_PREP_PR_WINDOW_START))
    end = content.index(_norm(_PREP_PR_WINDOW_END), start)
    window = content[start:end]
    assert "after 180s" in window
    assert "do not wait" in window
    assert (
        "details: foreground ceiling 180s exceeded at <started>; not backgrounded "
        "(headless). Last captured output:"
    ) in window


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
