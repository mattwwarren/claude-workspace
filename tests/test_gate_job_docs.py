"""Doc guards: finalize, /prep-pr and ship-it run gates and pushes as gate jobs.

The command prose that headless workers load tells them to run each quality
gate and each `git push` on the PR and finalize sites through the detached
gate job runner (`.claude/scripts/gate_job.py`), poll it in foreground calls of
at least 200000 ms, and read the DONE line as the only verdict. A job that is
not run parks `gate_not_run`; nothing on these sites still uses the old
per-gate ceiling (`gate-timeout`, `gate-elapsed`, `gate_timeout`). These tests
pin that prose, every copy of the runner resolver fence, and each push site's
not-run disposition and fetch-and-compare.
"""

from __future__ import annotations

import re
import textwrap
from typing import TYPE_CHECKING

import pytest

from tests._shared.step25_gates import (
    GateBed,
    fill_gate_fence,
    gate2_launch_fence,
    impl_gate_job_body,
)
from tests._shared.workflow_text import _REPO_ROOT, _cmd, _norm, _section_between
from tests._tool_fakes import prepend_to_path

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from tests._shared.gate_job_fixtures import GateJobs

_RESOLVER_FENCE = "\n".join(
    (
        'GATE_JOB=""',
        "for candidate in .claude/scripts/gate_job.py scripts/gate_job.py"
        ' "$HOME/.claude/scripts/gate_job.py"; do',
        '  if [ -r "$candidate" ]; then GATE_JOB="$candidate"; break; fi',
        "done",
        'if [ -n "$GATE_JOB" ] && ! python3 "$GATE_JOB" --help >/dev/null 2>&1;'
        ' then GATE_JOB=""; fi',
        'echo "GATE_JOB=$GATE_JOB"',
        "",
    )
)
_FENCE_RE = re.compile(
    r'^([ \t]*)```bash\n\1GATE_JOB=""\n(.*?)^\1```', re.MULTILINE | re.DOTALL
)
_FENCE_COPIES = {
    "prep-pr.md": 2,
    "auto-dev-finalize.md": 1,
    "ship-it.md": 1,
    "auto-dev-impl.md": 1,
    "auto-dev.md": 1,
    "auto-dev-review.md": 1,
}
_FORBIDDEN = (
    "gate_timeout",
    '"$PREP_PR_STATE" gate-timeout',
    "gate-timeout <",
    "gate-elapsed",
    "run_in_background: true",
    "foreground_ceiling_s",
)
_TIMEOUT_WRAPPER = re.compile(r"`timeout \d+`|`timeout <N>`")


def _prep_pr_step(number: int) -> str:
    return _section_between(
        _cmd("prep-pr.md"), f"## Step {number}:", f"## Step {number + 1}:"
    )


def _prep_pr_step7() -> str:
    return _section_between(
        _cmd("prep-pr.md"), "## Step 7: Run Quality Gates", "### Loop Control"
    )


def _ship_it_step2() -> str:
    return _section_between(
        _cmd("ship-it.md"), "## Step 2: Confirm branch is pushed", "## Step 3"
    )


def _finalize_site(start: str, end: str) -> str:
    return _section_between(_cmd("auto-dev-finalize.md"), start, end)


def _finalize_4c1b() -> str:
    return _finalize_site("#### Step 4c.1b", "#### Step 4c.2")


def _finalize_4c2() -> str:
    # The spawn prompt's gate and push bullets, up to the return classifiers.
    return _finalize_site("#### Step 4c.2", "**Base-branch-state classifier")


def _finalize_step_4c5() -> str:
    return _finalize_site("### Step 4c.5", "### Step 4c.6")


def _finalize_step_4c6() -> str:
    return _finalize_site("### Step 4c.6", "### Step 4d:")


def _finalize_gate_sites() -> str:
    """Finalize from Step 4c.1b through the end of Step 4c.6."""
    return _section_between(
        _cmd("auto-dev-finalize.md"), "#### Step 4c.1b", "### Step 4d:"
    )


def _impl_gate3() -> str:
    return _section_between(
        _cmd("auto-dev-impl.md"),
        "3. **Test command exit code is 0:**",
        "4. **Mypy/ruff clean",
    )


def _impl_agent_gate_job_bullet() -> str:
    return _section_between(
        _cmd("auto-dev-impl.md"),
        "- Instruction to run every quality gate and every `git push` as a gate job",
        "- Instruction never to improvise a Bash command",
    )


def _review_step3b() -> str:
    return _section_between(
        _cmd("auto-dev-review.md"),
        "3b. **Orchestrator fix gate**",
        "4. **Sparse-feedback gate",
    )


def _in_scope_sections() -> dict[str, str]:
    return {
        "impl Step 2.5 gate 3": _impl_gate3(),
        "impl agent gate jobs": _impl_agent_gate_job_bullet(),
        "review Step 3b": _review_step3b(),
        "prep-pr Step 1": _prep_pr_step(1),
        "prep-pr Step 7": _prep_pr_step7(),
        "prep-pr Step 8": _prep_pr_step(8),
        "ship-it Step 2": _ship_it_step2(),
        "finalize 4c.1b-4c.6": _finalize_gate_sites(),
        "finalize 4c.1b": _finalize_4c1b(),
        "finalize 4c.2": _finalize_4c2(),
        "finalize 4c.5": _finalize_step_4c5(),
        "finalize 4c.6": _finalize_step_4c6(),
    }


def _fences(text: str) -> list[str]:
    """Every resolver fence body, indentation removed, `GATE_JOB=""` first."""
    return [
        textwrap.dedent(
            "\n".join(
                line.removeprefix(match.group(1))
                for line in ('GATE_JOB=""\n' + match.group(2)).splitlines()
            )
            + "\n"
        )
        for match in _FENCE_RE.finditer(text)
    ]


@pytest.mark.parametrize("name", sorted(_in_scope_sections()))
def test_section_runs_jobs_and_reads_done_only(name: str) -> None:
    section = _norm(_in_scope_sections()[name])
    assert "run --name" in section, name
    assert "at least 200000" in section, name
    assert "`CW_GATE_JOB_DONE` line is the only verdict" in section, name


@pytest.mark.parametrize("name", sorted(_in_scope_sections()))
def test_section_carries_no_ceiling_machinery(name: str) -> None:
    section = _in_scope_sections()[name]
    for token in _FORBIDDEN:
        assert token not in section, (name, token)
    assert _TIMEOUT_WRAPPER.search(section) is None, name


@pytest.mark.parametrize(("doc", "count"), sorted(_FENCE_COPIES.items()))
def test_every_resolver_fence_is_identical(doc: str, count: int) -> None:
    fences = _fences(_cmd(doc, raw=True))
    assert len(fences) == count, doc
    for fence in fences:
        assert fence.startswith(_RESOLVER_FENCE), doc


def test_resolver_probes_the_repo_copy_before_the_install() -> None:
    probe = _RESOLVER_FENCE.splitlines()[1]
    assert probe.index(".claude/scripts/gate_job.py") < probe.index(
        " scripts/gate_job.py"
    )
    assert probe.index(" scripts/gate_job.py") < probe.index(
        '"$HOME/.claude/scripts/gate_job.py"'
    )


@pytest.mark.parametrize(
    "name",
    # ship-it Step 2 starts its push in the same call as the resolver, and
    # every later poll is the absolute command the runner prints. Step 4c.2
    # cites the Step 4c.5 fence, which says how to substitute its path.
    sorted(set(_in_scope_sections()) - {"ship-it Step 2", "finalize 4c.2"}),
)
def test_section_substitutes_the_printed_path_literally(name: str) -> None:
    section = _norm(_in_scope_sections()[name])
    assert "literally" in section, name


_PUSH_SITES = {
    "prep-pr Step 1": ('gate: "Step 1 sync-with-base push"', _prep_pr_step(1)),
    "prep-pr Step 8": ('gate: "Step 8 ship-it: push"', _prep_pr_step(8)),
    "ship-it Step 2": ('gate: "Step 8 ship-it: push"', _ship_it_step2()),
    "finalize 4c.2": ("`Step 4c.2 push`", _finalize_4c2()),
    "finalize 4c.5": ("`Step 4c.5 push`", _finalize_step_4c5()),
}


@pytest.mark.parametrize("site", sorted(_PUSH_SITES))
def test_push_site_parks_not_run_after_fetch_and_compare(site: str) -> None:
    label, text = _PUSH_SITES[site]
    section = _norm(text)
    assert label in section, site
    assert "gate_not_run" in section, site
    assert "--name push" in section, site
    assert "fetch-and-compare" in section, site
    assert 'test "$(git rev-parse origin/' in section, site


def test_finalize_4c1b_push_parks_not_run_after_fetch_and_compare() -> None:
    # 4c.1b has no push recipe of its own: it runs the Step 4c.2 one.
    section = _norm(_finalize_4c1b())
    assert "Run the ahead push as a gate job" in section
    assert 'from "Agent prompt must include" in Step 4c.2' in section
    assert "the fetch-and-compare shows `origin/<branch-name>` still behind" in section
    assert "create-path `gate_not_run` sentinel" in section
    assert "`Step 4c.1b push`" in section


def test_finalize_4c6_has_no_push_site() -> None:
    section = _norm(_finalize_step_4c6())
    assert "no commit, no push" in section
    assert "--name push" not in section
    assert "gate_not_run" in section


def test_finalize_4c5_gate_not_run_waits_only_on_a_named_job() -> None:
    bullet = _norm(
        _section_between(
            _finalize_step_4c5(),
            "**Step 4c.5 gate not run:**",
            "**All gates pass**",
        )
    )
    assert "for an earlier-named job id" in bullet
    assert "No runner, no id: revert directly." in bullet
    assert "A runner, no id: re-run the start call" in bullet


def test_finalize_4c5_reads_pre_merge_sha_from_output() -> None:
    section = _section_between(
        _cmd("auto-dev-finalize.md"), "### Step 4c.5", "### Step 4c.6"
    )
    assert 'echo "PRE_MERGE_SHA=$PRE_MERGE_SHA"' in section
    assert "git reset --hard $PRE_MERGE_SHA" in section
    assert "replace `$PRE_MERGE_SHA` with the SHA step 1 printed" in section
    assert "no autofix, no fix loop, no backgrounding" in section
    assert "`git reset --hard <PRE_MERGE_SHA>`" in section


def test_finalize_4c5_resolves_the_runner_before_both_merge_paths() -> None:
    section = _finalize_step_4c5()
    clean = section.index("**No conflicts** → push as a gate job (step 6)")
    assert section.index('GATE_JOB=""') < clean


@pytest.mark.parametrize(
    ("lead", "end"),
    [
        ("**Step 4c.5 gate not run:**", "**All gates pass**"),
        ("**Merge push not run**", "**Push-auth-failure check"),
    ],
)
def test_finalize_4c5_never_reverts_under_a_running_job(lead: str, end: str) -> None:
    bullet = _section_between(_finalize_step_4c5(), lead, end)
    wait = bullet.index("--wait-only")
    assert wait < bullet.index("git reset --hard <PRE_MERGE_SHA>")
    assert "never reset while" in bullet.lower()


@pytest.mark.parametrize(
    ("doc", "lead"),
    [("prep-pr.md", "2. **Verdict.**"), ("auto-dev.md", "`CW_GATE_JOB_STALE ")],
)
def test_a_stale_pass_never_commits_untracked_files(doc: str, lead: str) -> None:
    text = _cmd(doc)
    paragraph = _norm(text[text.index(lead) : text.index(lead) + 1200])
    assert "modifications to tracked files" in paragraph
    assert "untracked file it created" in paragraph


def test_auto_dev_rule_8_names_every_site_and_marker() -> None:
    section = _norm(
        _section_between(
            _cmd("auto-dev.md"), "8. **Gate jobs.**", "`auto-dev-review.md`'s Step 3a"
        )
    )
    for token in (
        "`/prep-pr` Steps 1, 7 and 8",
        "`CW_GATE_JOB_DONE ",
        "`CW_GATE_JOB_PENDING`",
        "`CW_GATE_JOB_LOST ",
        "`CW_GATE_JOB_NOT_RUN ",
        "`CW_GATE_JOB_STALE ",
        "`CW_GATE_JOB_COLLECTED ",
        "`CW_GATE_JOB_FINISHED`",
        "`CW_GATE_JOB_ERROR ",
        "is the only verdict",
        "at least 200000",
        "job=none",
        "--wait-only",
        "gate_not_run",
        "supersedes rule 1's shell wrapper and rule 3's never-background rule",
        "an errored call never leads to a plain foreground run or a second push",
        "means the push landed, so go on with no second push",
        "every quality gate and every `git push`",
        "the impl agent",
        "Step 2.5",
        "the Step 3b fix gate",
        "the fix agent",
        "Mitigation 1",
        "`not_run (gate job): <line>`",
        "A subagent does not park",
        "rather than `impl_not_pushed`",
    ):
        assert token in section, token


_IMPL_REVIEW_ROW = "| S2.5 or S3b gate not run (headless)"


@pytest.mark.parametrize("doc", ["auto-dev.md", "headless-contract.md"])
def test_impl_and_review_not_run_row_parks_at_its_own_stage(doc: str) -> None:
    text = (
        _cmd(doc, raw=True)
        if doc == "auto-dev.md"
        else (_REPO_ROOT / "docs" / doc).read_text(encoding="utf-8")
    )
    row = next(line for line in text.splitlines() if line.startswith(_IMPL_REVIEW_ROW))
    for token in (
        '"gate_not_run"',
        '"stage2_impl"',
        '"stage3_review"',
        "`retry_eligible: false`",
        "`pr: null`",
        "`Step 2.5 gate not run: `",
        "`Step 3b fix gate not run: `",
        "no fix cycle consumed",
    ):
        assert token in row, (doc, token)


def test_review_step3b_runs_three_named_jobs_and_parks_not_run() -> None:
    section = _norm(_review_step3b())
    for token in (
        "--name step3b-tests",
        "--name step3b-ruff",
        "--name step3b-mypy",
        "`Step 3b fix gate not run: `",
        '"stage3_review"',
        "consumes no fix cycle",
    ):
        assert token in section, token


# --- #4268: the Step 2.5 job body, run end to end by the real runner ----------


@pytest.mark.usefixtures("clean_gate_env")
@pytest.mark.platform_sensitive
def test_step25_job_body_runs_to_done_and_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gate_jobs: GateJobs,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    """The impl body as a gate job: DONE ``exit=0``, the job state under the
    session worktree's ``.cw/gate-jobs``, the temp worktree removed and the
    owner record released, all from the one shell that claimed the path."""
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("session")
    tmpwt, tmpdir, owner = bed.paths(repo)
    monkeypatch.setenv("HOME", str(bed.home))
    prepend_to_path(monkeypatch, bed.bin_dir)
    monkeypatch.setenv("CW_GATE_ROOT", str(bed.gate_root))
    monkeypatch.setenv("CW_RESOLVE_INSTALLED_WAIT_S", "0")
    marker = tmp_path / "ran"
    body = fill_gate_fence(impl_gate_job_body(), test_command=f"touch {marker}")
    gate_jobs.track(repo)
    monkeypatch.chdir(repo)

    code = gate_jobs.module.main(
        ["run", "--name", "step25-gates", "--command", body, "--wait-seconds", "120"]
    )

    assert code == 0, _job_logs(repo)
    assert marker.exists()
    [job_id] = gate_jobs.job_dirs(repo)
    assert (repo / ".cw" / "gate-jobs" / job_id / "exit.json").exists()
    assert not tmpwt.exists()
    assert not tmpdir.exists()
    assert not owner.exists()


def _job_logs(repo: Path) -> str:
    """Every job log under *repo*, for a failing assertion's message."""
    logs = sorted((repo / ".cw" / "gate-jobs").glob("*/*.log"))
    return "\n".join(log.read_text(encoding="utf-8", errors="replace") for log in logs)


# --- #4268: the invariant, no path ends a gate because time passed ------------

_GATE_CLOCK = re.compile(r"\btimeout\s+\d")
_CLOCK_PHRASES = (
    "test suite or build gets up to",
    "timeout 600",
    "timeout 1800",
    "wall-clock timeout",
    "agent timed out",
)


def test_no_command_doc_fence_carries_a_shell_clock() -> None:
    from tests._shared.workflow_text import _bash_fences

    offenders = [
        path.name
        for path in sorted((_REPO_ROOT / ".claude" / "commands").glob("*.md"))
        for fence in _bash_fences(path.read_text(encoding="utf-8"))
        if _GATE_CLOCK.search(fence)
    ]
    assert offenders == []


@pytest.mark.parametrize("phrase", _CLOCK_PHRASES)
def test_no_command_doc_names_a_gate_or_agent_clock(phrase: str) -> None:
    commands = _REPO_ROOT / ".claude" / "commands"
    offenders = [
        path.name
        for path in sorted(commands.glob("*.md"))
        if phrase in path.read_text(encoding="utf-8")
    ]
    assert offenders == [], phrase


@pytest.mark.parametrize("stage", ["plan", "impl", "review", "clean", "finalize"])
def test_no_opencode_prompt_wraps_a_command_in_a_clock(stage: str) -> None:
    from pathlib import Path

    from cw.opencode_runner import build_stage_prompt

    prompt = build_stage_prompt(
        "review" if stage == "clean" else stage,
        "T-1",
        Path("/wt"),
        session_id="abc123",
        clean_review=stage == "clean",
    )
    assert _GATE_CLOCK.search(prompt) is None, stage


def test_prep_pr_state_has_no_poll_limit() -> None:
    from tests._shared.guard_fences import load_guard_script_module

    module = load_guard_script_module(
        _REPO_ROOT / ".claude" / "scripts" / "prep_pr_state.py", "prep_pr_state"
    )
    assert not hasattr(module, "GATE_POLL_CEILING_SECONDS")
    assert not hasattr(module, "cmd_gate_elapsed")


def test_adr_0014_states_the_gate_job_invariant() -> None:
    adr = _norm(
        (_REPO_ROOT / "docs" / "adr" / "0014-timers-never-destroy-work.md").read_text(
            encoding="utf-8"
        )
    )
    start = adr.index("## Clarification (#4268): a quality gate job has no time limit")
    clarification = adr[start : adr.index("## Alternatives considered")]
    assert "No path ends a gate job because time passed." in clarification
    assert "One cut-off outside gate jobs remains" in clarification


def test_adr_0014_states_the_repair_job_invariant() -> None:
    adr = _norm(
        (_REPO_ROOT / "docs" / "adr" / "0014-timers-never-destroy-work.md").read_text(
            encoding="utf-8"
        )
    )
    start = adr.index("## Clarification (#4269): a repair-path command has no time")
    clarification = adr[start : adr.index("## Alternatives considered")]
    assert "Slow is a signal." in clarification
    assert "Nothing is killed" in clarification


def test_step25_gate2_runs_as_its_own_gate_job() -> None:
    """Rule 8: gate 2 is a Step 2.5 gate, so it launches as a job (#4268)."""
    fence = gate2_launch_fence()
    launch = 'python3 <GATE_JOB> run --name step25-gate2 --command "$GATE_BODY"'
    assert fence.rstrip().splitlines()[-1].strip() == launch
