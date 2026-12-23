"""Guard tests for the CHANGELOG-freeze wiring in CI and pre-commit (#2304).

`.claude/scripts/check_changelog_frozen.py` needs every release tag present
locally, so the CI checkout must fetch tags and the CI step must pass
`--require-tags` (a missing tag fails there). The local pre-commit hook must
NOT pass it: an unfetched tag on a dev checkout warns and passes instead of
blocking the commit.

It also guards that every job in every `.github/workflows/*.yml` carries a
bounded `timeout-minutes` (#1937), and that `actionlint` is pinned as an
upstream pre-commit hook which CI's all-hooks pre-commit step runs (#1626).

Finally it pins the coverage wiring (#2249): the unit run measures both
`src/cw` and `.claude/scripts`, each tree has its own floor (never one blended
figure), and CI, the pre-push hook and CLAUDE.md gate 10 agree on both.

It also pins the platform split: the full gate suite runs on Linux only, and
the `test-macos` job runs a serial portability smoke suite without coverage
on pull requests only. A new PR push
cancels the PR's in-flight run. Runs on `main` get one concurrency group per
commit (#4349): a shared group would let a newer merge cancel a pending run,
and Release Tag tags only a commit whose CI run succeeded.

The unit shards write coverage data only and `test` writes the XML report
(#4349, #4540). The floors step prints the one coverage table per source tree,
listing only files below 100%.

The Ubuntu unit suite runs as four shards (#4327, #4540), with the integration
tests on shard 1. `test` must fail unless every Ubuntu job succeeded, the shards
partition the suite, and the combined coverage gets the same floors and patch
gate as a single run.
"""

from __future__ import annotations

import fnmatch
import os
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from cw.codex_review._context import _load_claude_md_quality_gates
from tests._ci_shard_plugin import NUM_SHARDS_OPT, REPORT_OPT, SHARD_INDEX_OPT
from tests._shared.git_repos import _clean_git_env
from tests._shared.workflow_text import _bash_fences, _load_workflow
from tests._tool_fakes import shim_env, write_bin_stub

if TYPE_CHECKING:
    from collections.abc import Callable

ROOT = Path(__file__).parent.parent
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
PRE_COMMIT_CONFIG = ROOT / ".pre-commit-config.yaml"

JOB_ID = "test"
GATES_JOB_ID = "test-gates"
UNIT_JOB_ID = "test-unit"
UBUNTU_JOB_IDS = (GATES_JOB_ID, UNIT_JOB_ID, JOB_ID)
COMBINE_STEP_NAME = "Combine shard coverage"
# The nightly ceiling, far below GitHub's 360-minute default.
MAX_JOB_TIMEOUT_MINUTES = 30
FREEZE_STEP_NAME = "Freeze released CHANGELOG sections"
FREEZE_HOOK_ID = "changelog-frozen"
SCRIPT = ".claude/scripts/check_changelog_frozen.py"
REQUIRE_TAGS = "--require-tags"
ACTIONLINT_HOOK_ID = "actionlint"
ACTIONLINT_REPO = "https://github.com/rhysd/actionlint"
PINNED_REV = re.compile(r"v\d+\.\d+\.\d+")
# Shape only, so a later shellcheck bump needs no test edit.
PINNED_SHELLCHECK = re.compile(
    r"github\.com/wasilibs/go-shellcheck/cmd/shellcheck@v\d+\.\d+\.\d+"
)
PRE_COMMIT_STEP_NAME = "Validate pre-commit hook config"
DIFF_COVER_HOOK_ID = "diff-cover"
# Stage names under which a hook fires on `git commit`.
COMMIT_STAGES = {"pre-commit", "commit"}
# `uv run --extra mcp pytest ...`: the tokens right after `uv run`.
MCP_PYTEST_PREFIX = ["--extra", "mcp", "pytest"]
UNIT_STEP_NAME = "Test (unit) with coverage"
INTEGRATION_STEP_NAME = "Test (integration)"
FLOORS_STEP_NAME = "Coverage floors (per source tree)"
UBUNTU = "ubuntu-latest"
# The required status check in the `main` ruleset.
UBUNTU_CHECK_NAME = "test (ubuntu-latest, 3.13)"
MACOS_JOB_ID = "test-macos"
MACOS_RUNNER = "macos-latest"
# The check name the old macOS matrix leg reported; branch protection requires it.
MACOS_CHECK_NAME = "test (macos-latest, 3.13)"
PLATFORM_MARKER = "platform_sensitive"
PYPROJECT = ROOT / "pyproject.toml"
PR_ONLY_IF = "github.event_name == 'pull_request'"
CONCURRENCY_GROUP = (
    "ci-${{ github.event_name == 'pull_request' && github.ref || github.sha }}"
)
CANCEL_PR_ONLY = "${{ github.event_name == 'pull_request' }}"
TESTS_DIR = ROOT / "tests"
STEP_SCRIPT_TIMEOUT_SECONDS = 30
PATCH_STEP_NAME = "Patch coverage (diff-cover vs origin/main)"
CLAUDE_MD = ROOT / "CLAUDE.md"
# `--cov=` targets every coverage-measuring pytest run must carry (#2249).
COV_TARGETS = {"cw", ".claude/scripts"}
# Per-tree `coverage report --include=<tree> --fail-under=<floor>` floors.
EXPECTED_FLOORS = {"src/cw/*": 88, ".claude/scripts/*": 84}
DIFF_COVER_COMMAND = (
    "uv run diff-cover coverage.xml --compare-branch=origin/main --fail-under=90"
)
COV_FLAG = "--cov="
COV_REPORT_FLAG = "--cov-report="
INTEGRATION_FILES_FLAG = "--integration-files="
INCLUDE_FLAG = "--include="
FAIL_UNDER_FLAG = "--fail-under="
COVERAGE_REPORT_PREFIX = ["uv", "run", "coverage", "report"]
FLOOR_PAIR = re.compile(r"--include='([^']+)'\s+--fail-under=(\d+)")
FENCE_COV_TARGET = re.compile(r"--cov=(\S+)")
# The CLAUDE.md `## Development` block's coverage command (outside Quality Gates).
DEV_BLOCK_COVERAGE_PREFIX = "uv run pytest tests/ --cov="


def _steps(job_id: str = JOB_ID) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = _load_workflow(CI_WORKFLOW)["jobs"][job_id]["steps"]
    return steps


def _checkout_step(job_id: str = JOB_ID) -> dict[str, Any]:
    for step in _steps(job_id):
        if str(step.get("uses", "")).startswith("actions/checkout@"):
            return step
    message = f"ci.yml job {job_id!r} has no actions/checkout step"
    raise AssertionError(message)


def _hook_repo(hook_id: str) -> dict[str, Any]:
    """The `.pre-commit-config.yaml` `repos:` entry declaring `hook_id`."""
    config: dict[str, Any] = yaml.safe_load(PRE_COMMIT_CONFIG.read_text())
    for repo in config["repos"]:
        if any(hook.get("id") == hook_id for hook in repo.get("hooks", [])):
            return dict(repo)
    message = f"no {hook_id!r} hook in .pre-commit-config.yaml"
    raise AssertionError(message)


def _hook(hook_id: str) -> dict[str, Any]:
    for hook in _hook_repo(hook_id)["hooks"]:
        if hook.get("id") == hook_id:
            return dict(hook)
    message = f"no {hook_id!r} hook in .pre-commit-config.yaml"
    raise AssertionError(message)


def _all_hooks() -> list[dict[str, Any]]:
    """Every hook declared in `.pre-commit-config.yaml`, across all repos."""
    config: dict[str, Any] = yaml.safe_load(PRE_COMMIT_CONFIG.read_text())
    return [dict(hook) for repo in config["repos"] for hook in repo.get("hooks", [])]


def test_ci_workflow_fetches_tags_and_requires_flag() -> None:
    # Every job that reads git history or tags needs them, the shards included.
    for job_id in UBUNTU_JOB_IDS:
        with_block = _checkout_step(job_id)["with"]
        assert with_block["fetch-depth"] == 0, job_id
        assert with_block["fetch-tags"] is True, job_id

    run = _step(FREEZE_STEP_NAME, GATES_JOB_ID)["run"]
    assert SCRIPT in run
    assert REQUIRE_TAGS in run.split()


def test_pre_commit_hook_omits_require_tags() -> None:
    hook = _hook(FREEZE_HOOK_ID)
    assert SCRIPT in hook["entry"]
    assert REQUIRE_TAGS not in hook["entry"]
    assert hook["pass_filenames"] is False
    assert hook["files"] == r"^CHANGELOG\.md$"


def test_pre_commit_hook_pins_wired_and_mypy_unchanged() -> None:
    mypy = _hook("mypy")
    assert mypy["args"] == ["--strict", "--python-version=3.13"]
    assert mypy["pass_filenames"] is False
    assert mypy["entry"] == "mypy src/"

    pins = _hook("hook-pins")
    assert "check_hook_pins.py" in pins["entry"]
    assert pins["pass_filenames"] is False
    pattern = pins["files"]
    assert re.search(pattern, ".pre-commit-config.yaml")
    assert re.search(pattern, "uv.lock")
    assert not re.search(pattern, "pyproject.toml")


def test_every_ci_job_has_a_bounded_timeout() -> None:
    workflow_files = sorted(
        [*WORKFLOWS_DIR.glob("*.yml"), *WORKFLOWS_DIR.glob("*.yaml")]
    )
    assert workflow_files, f"no workflow files under {WORKFLOWS_DIR}"

    seen: set[tuple[str, str]] = set()
    violations: list[str] = []
    for path in workflow_files:
        jobs = _load_workflow(path)["jobs"]
        assert jobs, f"{path.name} defines no jobs"
        for job_id, job in jobs.items():
            seen.add((path.name, job_id))
            timeout = job.get("timeout-minutes")
            # YAML `true` is a bool, and bool is an int subclass, so exclude it.
            bounded = (
                isinstance(timeout, int)
                and not isinstance(timeout, bool)
                and 0 < timeout <= MAX_JOB_TIMEOUT_MINUTES
            )
            if not bounded:
                violations.append(f"{path.name}:{job_id} timeout-minutes={timeout!r}")

    required = {
        ("ci.yml", GATES_JOB_ID),
        ("ci.yml", UNIT_JOB_ID),
        ("ci.yml", "test"),
        ("ci.yml", MACOS_JOB_ID),
        ("ci.yml", "package-smoke"),
    }
    assert required <= seen, f"required ci.yml jobs missing: {sorted(required - seen)}"
    assert not violations, (
        "jobs without an integer timeout-minutes in "
        f"1..{MAX_JOB_TIMEOUT_MINUTES}: {violations}"
    )


def test_pre_commit_declares_actionlint_from_pinned_upstream() -> None:
    """The official hook repo, pinned to a release tag, using the `golang`
    hook -- not `actionlint-system` (needs a preinstalled binary) or
    `actionlint-docker` (needs a daemon)."""
    repo = _hook_repo(ACTIONLINT_HOOK_ID)
    assert repo["repo"] == ACTIONLINT_REPO
    assert PINNED_REV.fullmatch(repo["rev"]), repo["rev"]
    assert [hook["id"] for hook in repo["hooks"]] == [ACTIONLINT_HOOK_ID]


def test_actionlint_hook_pins_shellcheck() -> None:
    """A host shellcheck of another version must not decide what the hook
    reports: the pinned one is built into the hook environment (#4461)."""
    dependencies = _hook(ACTIONLINT_HOOK_ID).get("additional_dependencies", [])
    assert len(dependencies) == 1, dependencies
    assert PINNED_SHELLCHECK.fullmatch(dependencies[0]), dependencies


def test_ci_pre_commit_step_runs_actionlint() -> None:
    """CI has no dedicated actionlint step: the all-hooks pre-commit step runs
    it. Pin that the step still runs every hook and never skips this one."""
    assert _hook(ACTIONLINT_HOOK_ID)
    step = _step(PRE_COMMIT_STEP_NAME, GATES_JOB_ID)
    argv = step["run"].split()
    # `uv run pre-commit run ...`: the first `run` is uv's, so anchor on pre-commit.
    run_at = argv.index("pre-commit") + 1
    assert argv[run_at] == "run", argv
    assert "--all-files" in argv
    # A positional hook id after `run` would narrow the step to that one hook.
    assert all(arg.startswith("-") for arg in argv[run_at + 1 :]), argv
    skipped = str(step.get("env", {}).get("SKIP", "")).split(",")
    assert ACTIONLINT_HOOK_ID not in [name.strip() for name in skipped]


def _uv_run_pytest_argvs(entry: str) -> list[list[str]]:
    """Every `uv run ... pytest ...` invocation inside a hook `entry`.

    A hook entry is either a bare command or a `bash -c '<a && b && c>'`
    script; the latter is split on `&&` so each chained command is checked.
    """
    argv = shlex.split(entry)
    if argv[:2] == ["bash", "-c"]:
        commands = [shlex.split(part) for part in argv[2].split("&&")]
    else:
        commands = [argv]
    return [
        command
        for command in commands
        if command[:2] == ["uv", "run"] and "pytest" in command
    ]


def test_no_commit_stage_hook_runs_the_test_suite() -> None:
    """A commit hook runs on every commit, including each fix-cycle commit a
    worker makes, so it must stay fast: the suite belongs to CLAUDE.md gate 10,
    CI and the pre-push diff-cover hook.

    A hook with no `stages` key fires at every stage, commit included, which is
    pre-commit's default, so only an explicit stage list that leaves out the
    commit stages exempts a hook.
    """
    offenders = []
    for hook in _all_hooks():
        stages = hook.get("stages")
        fires_on_commit = stages is None or COMMIT_STAGES & set(stages)
        if fires_on_commit and "pytest" in str(hook.get("entry", "")):
            offenders.append(hook.get("id"))
    assert offenders == [], f"commit-stage hooks run pytest: {offenders}"


def test_pre_commit_diff_cover_hook_syncs_mcp_extra() -> None:
    """The pre-push diff-cover hook runs pytest, so it needs the same
    `--extra mcp` as CLAUDE.md gate 10 (#2242)."""
    hook = _hook(DIFF_COVER_HOOK_ID)
    assert "pre-push" in hook["stages"]
    invocations = _uv_run_pytest_argvs(hook["entry"])
    assert invocations, "diff-cover hook has no `uv run ... pytest` invocation"
    for argv in invocations:
        assert argv[2:5] == MCP_PYTEST_PREFIX, argv


# ---------------------------------------------------------------------------
# #3076: pre-push is opt-in, and its hook cannot inherit git's GIT_* env
# ---------------------------------------------------------------------------

GIT_ENV_UNSET = "unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE;"
INSTALL_PARAGRAPH_START = "The commit hook must be installed"


def test_pre_commit_does_not_install_pre_push_by_default() -> None:
    """A plain `pre-commit install` must write the commit hook only."""
    config = yaml.safe_load(PRE_COMMIT_CONFIG.read_text())
    assert config["default_install_hook_types"] == ["pre-commit"]


def test_diff_cover_hook_still_runs_at_pre_push() -> None:
    """Opt-in install, unchanged stage: `--hook-type pre-push` still wires it."""
    assert "pre-push" in _hook(DIFF_COVER_HOOK_ID)["stages"]


def test_diff_cover_entry_unsets_git_env_before_pytest() -> None:
    """git exports GIT_DIR into a pre-push hook run from a linked worktree; the
    suite's own git calls must not inherit it."""
    script = shlex.split(_hook(DIFF_COVER_HOOK_ID)["entry"])[2]
    assert script.startswith(GIT_ENV_UNSET), script
    assert script.index(GIT_ENV_UNSET) < script.index("uv run"), script


def _claude_md_paragraph(start: str) -> str:
    """The blank-line-delimited CLAUDE.md paragraph beginning with *start*."""
    for paragraph in CLAUDE_MD.read_text(encoding="utf-8").split("\n\n"):
        if paragraph.startswith(start):
            return paragraph
    message = f"no CLAUDE.md paragraph starts with {start!r}"
    raise AssertionError(message)


def test_claude_md_pre_push_is_opt_in() -> None:
    paragraph = _claude_md_paragraph(INSTALL_PARAGRAPH_START)
    assert "--hook-type pre-commit" in paragraph
    assert "--hook-type pre-push" in paragraph
    assert "opt-in" in paragraph
    assert "must not run `pre-commit install`" in paragraph


# ---------------------------------------------------------------------------
# #2249: both source trees measured, one floor per tree
# ---------------------------------------------------------------------------


def _step(name: str, job_id: str = JOB_ID) -> dict[str, Any]:
    """The single ci.yml step named *name* in *job_id* (default: `test`)."""
    matches = [step for step in _steps(job_id) if step.get("name") == name]
    assert len(matches) == 1, f"expected one {name!r} step in {job_id}, got {matches}"
    return matches[0]


def _cov_targets(argv: list[str]) -> set[str]:
    return {arg.removeprefix(COV_FLAG) for arg in argv if arg.startswith(COV_FLAG)}


def _flag_values(argv: list[str], flag: str) -> list[str]:
    return [arg.removeprefix(flag) for arg in argv if arg.startswith(flag)]


def _ci_floors() -> dict[str, int]:
    """`{tree glob: floor}` parsed from the floors step's `coverage report` lines."""
    floors: dict[str, int] = {}
    for line in _step(FLOORS_STEP_NAME)["run"].splitlines():
        if not line.strip():
            continue
        argv = shlex.split(line)
        assert argv[:4] == COVERAGE_REPORT_PREFIX, argv
        include = _flag_values(argv, INCLUDE_FLAG)
        floor = _flag_values(argv, FAIL_UNDER_FLAG)
        assert len(include) == len(floor) == 1, argv
        floors[include[0]] = int(floor[0])
    return floors


def _claude_md_gate_fence() -> str:
    """The single bash fence of CLAUDE.md's `## Quality Gates` section."""
    section = _load_claude_md_quality_gates(ROOT)
    assert section is not None, "CLAUDE.md has no `## Quality Gates` section"
    fences = _bash_fences(section)
    assert len(fences) == 1, f"expected one bash fence in Quality Gates, got {fences}"
    return fences[0]


def test_unit_step_measures_both_trees_without_blended_floor() -> None:
    argv = shlex.split(_step(UNIT_STEP_NAME, UNIT_JOB_ID)["run"])
    assert _cov_targets(argv) == COV_TARGETS, argv
    # Each shard writes data only: the XML and the floors come from the combined
    # file in `test`, so the shard step suppresses every report (#4327).
    assert _flag_values(argv, COV_REPORT_FLAG) == [""], argv
    assert not [arg for arg in argv if arg.startswith("--cov-fail-under")], (
        "a blended --cov-fail-under hides a src/cw regression behind the scripts "
        "tree; per-tree floors live in the floors step (#2249)"
    )
    marker_at = argv.index("-m") + 1
    assert argv[marker_at] == "not integration", argv


def test_integration_step_reuses_unit_collection() -> None:
    unit = shlex.split(_step(UNIT_STEP_NAME, UNIT_JOB_ID)["run"])
    integration = shlex.split(_step(INTEGRATION_STEP_NAME, UNIT_JOB_ID)["run"])
    assert "tests/" in unit
    assert _flag_values(unit, INTEGRATION_FILES_FLAG) == [
        "$RUNNER_TEMP/integration.txt"
    ]
    assert "@$RUNNER_TEMP/integration.txt" in integration
    assert "tests/" not in integration


def test_ci_has_per_tree_coverage_floors_step() -> None:
    names = [step.get("name") for step in _steps()]
    assert names.count(FLOORS_STEP_NAME) == 1, names
    floors_at = names.index(FLOORS_STEP_NAME)
    assert floors_at == names.index(COMBINE_STEP_NAME) + 1, (
        "the floors step must read the combined `.coverage` after the combine step"
    )
    assert floors_at < names.index(PATCH_STEP_NAME), names
    # The job is ubuntu-only, so no step needs an OS gate; one left behind
    # would mean the job grew a second OS again.
    assert "if" not in _step(FLOORS_STEP_NAME)
    assert "if" not in _step(UNIT_STEP_NAME, UNIT_JOB_ID)
    assert _ci_floors() == EXPECTED_FLOORS


def test_ci_diff_cover_invocation_unchanged() -> None:
    assert DIFF_COVER_COMMAND in _step(PATCH_STEP_NAME)["run"]


def test_cov_targets_and_floors_agree_across_ci_hook_and_claude_md() -> None:
    ci_targets = _cov_targets(shlex.split(_step(UNIT_STEP_NAME, UNIT_JOB_ID)["run"]))
    hook_invocations = _uv_run_pytest_argvs(_hook(DIFF_COVER_HOOK_ID)["entry"])
    assert len(hook_invocations) == 1, hook_invocations
    hook_targets = _cov_targets(hook_invocations[0])
    # Scoped to the fence: the prose around it must not feed either regex.
    fence = _claude_md_gate_fence()
    fence_targets = set(FENCE_COV_TARGET.findall(fence))
    assert ci_targets == hook_targets == fence_targets == COV_TARGETS, (
        ci_targets,
        hook_targets,
        fence_targets,
    )

    fence_floors = {tree: int(floor) for tree, floor in FLOOR_PAIR.findall(fence)}
    assert fence_floors == _ci_floors() == EXPECTED_FLOORS

    # The `## Development` block sits outside `## Quality Gates`.
    dev_lines = [
        line.split(" #", 1)[0].strip()
        for line in CLAUDE_MD.read_text(encoding="utf-8").splitlines()
        if line.startswith(DEV_BLOCK_COVERAGE_PREFIX)
    ]
    assert len(dev_lines) == 1, dev_lines
    assert _cov_targets(dev_lines[0].split()) == COV_TARGETS, dev_lines[0]


def _xdist_workers(argv: list[str]) -> str | None:
    """The value after a `-n` worker flag in `argv`, or None when absent (#3070)."""
    if "-n" not in argv or argv.index("-n") + 1 >= len(argv):
        return None
    return argv[argv.index("-n") + 1]


def test_unit_runs_use_xdist_in_ci_hook_and_claude_md() -> None:
    # #3070: a serial unit run outgrew the 600s foreground cap that clamps every
    # gate. CI, the pre-push diff-cover hook and CLAUDE.md gate 10 must all run the
    # non-integration suite under xdist. Gate 11 (integration) stays serial.
    ci_argv = shlex.split(_step(UNIT_STEP_NAME, UNIT_JOB_ID)["run"])
    hook_invocations = _uv_run_pytest_argvs(_hook(DIFF_COVER_HOOK_ID)["entry"])
    assert len(hook_invocations) == 1, hook_invocations
    fence = _claude_md_gate_fence().replace("\\\n", " ")
    gate_line = next(
        line for line in fence.splitlines() if "-m 'not integration'" in line
    )
    claude_argv = shlex.split(gate_line.split(" #", 1)[0].split("&&", 1)[0])
    hook_argv = hook_invocations[0]
    assert (
        _xdist_workers(ci_argv)
        == _xdist_workers(hook_argv)
        == _xdist_workers(claude_argv)
        == "logical"
    ), (ci_argv, hook_argv, claude_argv)
    integration_argv = shlex.split(_step(INTEGRATION_STEP_NAME, UNIT_JOB_ID)["run"])
    assert _xdist_workers(integration_argv) is None, integration_argv


def test_pre_push_diff_cover_hook_measures_scripts_tree() -> None:
    entry = _hook(DIFF_COVER_HOOK_ID)["entry"]
    invocations = _uv_run_pytest_argvs(entry)
    assert len(invocations) == 1, invocations
    argv = invocations[0]
    assert _cov_targets(argv) == COV_TARGETS, argv
    assert "--cov-report=xml" in argv
    script = shlex.split(entry)[2]
    assert script.split("&&")[-1].strip() == DIFF_COVER_COMMAND, script


PROBE_RELPATH = ".claude/scripts/probe_script.py"
PROBE_SOURCE = "x = 1\ny = 2\n"
DIFF_COVER_FAIL_EXIT = 1


def _two_source_cobertura(repo: Path, hits: int) -> str:
    """Cobertura XML shaped as `--cov=cw --cov=.claude/scripts` writes it.

    coverage.py emits one `<source>` per measured root and gives a script's
    class a `filename` relative to its own root: just `probe_script.py`.
    """
    lines = "".join(f'<line number="{n}" hits="{hits}"/>' for n in (1, 2))
    return (
        '<?xml version="1.0" ?>\n'
        '<coverage version="7" line-rate="0" branch-rate="0">'
        f"<sources><source>{repo}</source>"
        f"<source>{repo / '.claude' / 'scripts'}</source></sources>"
        '<packages><package name="." line-rate="0" branch-rate="0"><classes>'
        '<class name="probe_script.py" filename="probe_script.py" '
        f'line-rate="0" branch-rate="0"><methods/><lines>{lines}</lines></class>'
        "</classes></package></packages></coverage>\n"
    )


def _new_file_diff(relpath: str, source: str) -> str:
    lines = source.splitlines()
    body = "".join(f"+{line}\n" for line in lines)
    return (
        f"diff --git a/{relpath} b/{relpath}\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        f"+++ b/{relpath}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n"
        f"{body}"
    )


def _assert_diff_cover_resolves(
    repo: Path, xml_name: str, relpath: str, expected_exit: int
) -> None:
    """Patch-gate *relpath*, as a wholly new file, against *xml_name*."""
    (repo / "change.diff").write_text(
        _new_file_diff(relpath, (repo / relpath).read_text())
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "diff_cover.diff_cover_tool",
            xml_name,
            "--diff-file",
            "change.diff",
            "--fail-under=90",
        ],
        cwd=repo,
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )

    output = result.stdout + result.stderr
    assert result.returncode == expected_exit, output
    # Listed by path (covered or not), so the class resolved: not a vacuous pass.
    assert relpath in result.stdout, output
    assert "No lines with coverage information" not in output, output


@pytest.mark.parametrize(("hits", "expected_exit"), [(1, 0), (0, DIFF_COVER_FAIL_EXIT)])
def test_diff_cover_resolves_scripts_tree_path_from_two_source_xml(
    make_git_repo: Callable[..., Path], hits: int, expected_exit: int
) -> None:
    """diff-cover maps a script-root-relative class onto the diff's repo path.

    Without that mapping gate 12 reports "No lines with coverage information"
    and passes by vacuum on `.claude/scripts` diffs (#2249).
    """
    # git reports a symlink-resolved toplevel; the XML sources must match it.
    repo = make_git_repo("repo").resolve()
    probe = repo / PROBE_RELPATH
    probe.parent.mkdir(parents=True)
    probe.write_text(PROBE_SOURCE)
    (repo / "cov.xml").write_text(_two_source_cobertura(repo, hits))

    _assert_diff_cover_resolves(repo, "cov.xml", PROBE_RELPATH, expected_exit)


# ---------------------------------------------------------------------------
# Platform split: full suite on Linux, a platform_sensitive subset on macOS
# ---------------------------------------------------------------------------


def _job(job_id: str) -> dict[str, Any]:
    job: dict[str, Any] = _load_workflow(CI_WORKFLOW)["jobs"][job_id]
    return job


def _run_step_script(
    script: str, *, cwd: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run a step's literal `run` script the way GitHub Actions does."""
    return subprocess.run(
        # `-e` without pipefail: the shell GitHub Actions gives these steps.
        ["/bin/bash", "--noprofile", "--norc", "-e", "-c", script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=STEP_SCRIPT_TIMEOUT_SECONDS,
    )


def _macos_pytest_argv() -> list[str]:
    """The single `uv run pytest` invocation of the macOS job."""
    runs = [
        shlex.split(step["run"])
        for step in _job(MACOS_JOB_ID)["steps"]
        if "pytest" in str(step.get("run", ""))
    ]
    assert len(runs) == 1, runs
    return runs[0]


def test_full_suite_jobs_run_on_ubuntu_only() -> None:
    """The 10x-billed macOS runner must not re-run the platform-independent
    gates. The required `test (ubuntu-latest, 3.13)` check is a plain job with
    an explicit name, not a matrix leg that a new entry could rename."""
    for job_id in UBUNTU_JOB_IDS:
        assert _job(job_id)["runs-on"] == UBUNTU, job_id
    assert "strategy" not in _job(JOB_ID)
    assert _job(JOB_ID)["name"] == UBUNTU_CHECK_NAME


def test_macos_job_runs_only_the_platform_subset_without_coverage() -> None:
    job = _job(MACOS_JOB_ID)
    assert job["runs-on"] == MACOS_RUNNER
    assert job["name"] == MACOS_CHECK_NAME
    assert _macos_pytest_argv() == [
        "uv",
        "run",
        "pytest",
        "@tests/macos-smoke.txt",
        "--tb=short",
        "-m",
        PLATFORM_MARKER,
    ]


def test_macos_smoke_list_selects_individual_tests() -> None:
    # A directory or module would pull whole suites back onto the runner.
    nodes = (TESTS_DIR / "macos-smoke.txt").read_text(encoding="utf-8").splitlines()
    assert nodes
    for node in nodes:
        assert re.fullmatch(r"tests/test_\w+\.py::(?:\w+::)*test_\w+", node), node


def test_macos_job_runs_on_pull_requests_only() -> None:
    """The squash merge's push to `main` carries code the PR already ran here."""
    assert _job(MACOS_JOB_ID)["if"] == PR_ONLY_IF
    # The Linux jobs still run on `main`: they are the only check of the merged
    # result when the branch was behind `main` at merge time.
    for job_id in (GATES_JOB_ID, UNIT_JOB_ID):
        assert "if" not in _job(job_id), job_id
    # `test` runs even when a needed job failed, so it reports red instead of
    # being skipped (a skipped required check passes branch protection).
    assert _job(JOB_ID)["if"] == "always()"


def test_ci_cancels_superseded_pr_runs_and_keys_main_runs_per_commit() -> None:
    """A shared `main` group lets a newer merge cancel a pending run, even with
    `cancel-in-progress: false` (#4349), so `main` gets one group per SHA."""
    concurrency = _load_workflow(CI_WORKFLOW)["concurrency"]
    assert concurrency["group"] == CONCURRENCY_GROUP
    assert concurrency["cancel-in-progress"] == CANCEL_PR_ONLY


def test_unit_step_prints_no_coverage_table() -> None:
    """The floors step prints the only tables (#4349); a shard prints none and
    writes no XML, because its own figures cover a quarter of the suite."""
    argv = shlex.split(_step(UNIT_STEP_NAME, UNIT_JOB_ID)["run"])
    assert _flag_values(argv, COV_REPORT_FLAG) == [""]
    assert "--cov-report" not in argv


def test_coverage_report_skips_fully_covered_files() -> None:
    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    assert pyproject["tool"]["coverage"]["report"]["skip_covered"] is True


def test_integration_step_is_not_verbose() -> None:
    """`addopts` adds no verbosity, so no `-v` in the step or in the config
    means no per-test PASSED lines in the log (#4349)."""
    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    argv = shlex.split(_step(INTEGRATION_STEP_NAME, UNIT_JOB_ID)["run"])
    flags = [*argv, *pyproject["tool"]["pytest"]["ini_options"].get("addopts", [])]
    verbose = [
        flag for flag in flags if flag == "--verbose" or re.fullmatch(r"-v+", flag)
    ]
    assert verbose == []
    assert argv[argv.index("-m") + 1] == "integration"


def test_macos_job_installs_from_the_locked_lockfile() -> None:
    """With no `uv lock --check` in this job, `--locked` is what stops a stale
    lock from being silently re-resolved on the macOS runner."""
    syncs = [
        str(step["run"])
        for step in _job(MACOS_JOB_ID)["steps"]
        if str(step.get("run", "")).startswith("uv sync")
    ]
    assert len(syncs) == 1, syncs
    assert "--locked" in syncs[0].split()
    assert "--extra" in syncs[0].split()


def test_platform_marker_is_registered_and_applied() -> None:
    """An unregistered marker only warns, and an unapplied one selects nothing,
    so the macOS job would pass green having run no platform tests."""
    pytest_config = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    markers: list[str] = pytest_config["tool"]["pytest"]["ini_options"]["markers"]
    assert any(m.startswith(f"{PLATFORM_MARKER}:") for m in markers), markers
    marked = [
        path.name
        for path in TESTS_DIR.glob("test_*.py")
        if f"pytest.mark.{PLATFORM_MARKER}" in path.read_text(encoding="utf-8")
    ]
    assert marked, f"no test file carries pytest.mark.{PLATFORM_MARKER}"


# ---------------------------------------------------------------------------
# Merge-time CHANGELOG freeze re-check, Layer C (#3190)
# ---------------------------------------------------------------------------

MERGE_FREEZE_STEP_NAME = "Re-check CHANGELOG freeze against latest base"


def _merge_freeze_step() -> dict[str, Any]:
    matches = [s for s in _steps() if s.get("name") == MERGE_FREEZE_STEP_NAME]
    assert len(matches) == 1, f"expected one {MERGE_FREEZE_STEP_NAME!r} step"
    return matches[0]


def test_merge_freeze_step_is_the_last_step_of_test() -> None:
    assert _steps()[-1].get("name") == MERGE_FREEZE_STEP_NAME


def test_merge_freeze_step_is_pr_only_with_exact_env() -> None:
    step = _merge_freeze_step()

    assert step["if"] == PR_ONLY_IF
    assert step["env"] == {
        "BASE_REF": "${{ github.base_ref }}",
        "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
    }


def test_merge_freeze_step_run_is_injection_free_and_fails_open() -> None:
    run = _merge_freeze_step()["run"]

    assert "${{" not in run
    assert SCRIPT in run
    assert '--merge-into "origin/${BASE_REF}"' in run
    assert '--head "${HEAD_SHA}"' in run
    assert "--warn-on-error" in run
    assert REQUIRE_TAGS not in run
    assert re.search(r"if git fetch [^\n]*origin", run)
    assert "else" in run
    assert "::warning" in run.split("else", 1)[1]


def test_existing_freeze_step_keeps_require_tags_without_merge_into() -> None:
    tokens = _step(FREEZE_STEP_NAME, GATES_JOB_ID)["run"].split()

    assert REQUIRE_TAGS in tokens
    assert "--merge-into" not in tokens


def test_macos_job_has_no_merge_freeze_step() -> None:
    names = [s.get("name") for s in _job(MACOS_JOB_ID)["steps"]]

    assert MERGE_FREEZE_STEP_NAME not in names


# ---------------------------------------------------------------------------
# #4461: package-smoke steps capture their producer, then grep a here-string
# ---------------------------------------------------------------------------

PACKAGE_SMOKE_JOB_ID = "package-smoke"
# Stands in for `unzip` or `cw`: prints the test's text, exits with its status.
PRODUCER_STUB = """#!/bin/sh
printf '%s\\n' "$STUB_OUTPUT"
exit "$STUB_EXIT"
"""
COMMANDS_IN_WHEEL = "cw/data/commands"
# (step name, producer the step runs, text the step greps for)
SMOKE_STEPS = [
    *(
        (
            f"Smoke test - {label} command doc packaged",
            "unzip",
            f"{COMMANDS_IN_WHEEL}/{doc}.md",
        )
        for label, doc in (
            ("plan", "auto-dev-plan"),
            ("impl", "auto-dev-impl"),
            ("finalize", "auto-dev-finalize"),
            ("prep-pr", "prep-pr"),
        )
    ),
    ("Smoke test - guide data file", "cw", "orchestrating a sprint"),
]


def _run_smoke_step(
    tmp_path: Path, name: str, tool: str, *, output: str, producer_exit: int
) -> subprocess.CompletedProcess[str]:
    """Run the literal `run` script of a package-smoke step, *tool* stubbed."""
    scripts = [
        step["run"]
        for step in _job(PACKAGE_SMOKE_JOB_ID)["steps"]
        if step.get("name") == name
    ]
    assert len(scripts) == 1, f"expected one {name!r} step, got {scripts}"
    fake_bin = write_bin_stub(tmp_path, tool, PRODUCER_STUB)
    return _run_step_script(
        scripts[0],
        cwd=tmp_path,
        env=shim_env(fake_bin, STUB_OUTPUT=output, STUB_EXIT=str(producer_exit)),
    )


@pytest.mark.parametrize(("name", "tool", "pattern"), SMOKE_STEPS)
def test_smoke_step_passes_when_the_pattern_is_present(
    tmp_path: Path, name: str, tool: str, pattern: str
) -> None:
    result = _run_smoke_step(
        tmp_path, name, tool, output=f"before {pattern} after", producer_exit=0
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("name", "tool", "pattern"), SMOKE_STEPS)
def test_smoke_step_fails_when_the_pattern_is_absent(
    tmp_path: Path, name: str, tool: str, pattern: str
) -> None:
    result = _run_smoke_step(
        tmp_path, name, tool, output="unrelated listing", producer_exit=0
    )
    assert result.returncode != 0, f"{pattern!r} was absent: {result.stderr}"


@pytest.mark.parametrize(("name", "tool", "pattern"), SMOKE_STEPS)
def test_smoke_step_fails_when_the_producer_fails(
    tmp_path: Path, name: str, tool: str, pattern: str
) -> None:
    """A pipe into grep would mask this status; the capture keeps it."""
    result = _run_smoke_step(tmp_path, name, tool, output=pattern, producer_exit=1)
    assert result.returncode != 0, result.stderr


# ---------------------------------------------------------------------------
# Unit suite sharded across four runners, combined in `test` (#4327, #4540)
# ---------------------------------------------------------------------------

AGGREGATE_STEP_NAME = "Require every Ubuntu job to have succeeded"
PARTITION_STEP_NAME = "Check the shards partition the unit suite"
DOWNLOAD_STEP_NAME = "Download unit shard data"
COLLECT_STEP_NAME = "Collect shard coverage"
UPLOAD_STEP_NAME = "Upload shard data"
NUM_UNIT_SHARDS = 4
SHARD_EXPR = "${{ matrix.shard }}"
JOB_TOTAL_EXPR = "${{ strategy.job-total }}"
# GitHub expressions in a `run:` are not shell; a stand-in keeps shlex honest.
GITHUB_EXPR = re.compile(r"\$\{\{[^}]*\}\}")
# Flags the unit step passes as `--flag value`, so each consumes the next token.
SHARD_VALUE_FLAGS = (SHARD_INDEX_OPT, NUM_SHARDS_OPT)
# Every option the shard plugin registers: none belongs outside the unit step.
SHARD_FLAGS = (*SHARD_VALUE_FLAGS, REPORT_OPT)


def test_test_job_needs_every_ubuntu_job() -> None:
    """A future Ubuntu job must not be left out of the required check's `needs`."""
    needs = set(_job(JOB_ID)["needs"])
    all_job_ids = set(_load_workflow(CI_WORKFLOW)["jobs"])
    assert needs == all_job_ids - {JOB_ID, MACOS_JOB_ID, PACKAGE_SMOKE_JOB_ID}
    assert needs == {GATES_JOB_ID, UNIT_JOB_ID}


def test_nothing_in_ci_continues_on_error() -> None:
    """A tolerated failure leaves the job `success`, which `needs` cannot see."""
    assert "continue-on-error" not in CI_WORKFLOW.read_text(encoding="utf-8")


def test_aggregate_step_is_first_and_reads_only_needs_results() -> None:
    first = _steps()[0]
    assert first["name"] == AGGREGATE_STEP_NAME
    assert "if" not in first
    assert first["env"] == {"NEEDS_RESULTS": "${{ join(needs.*.result, ' ') }}"}


@pytest.mark.parametrize(
    ("results", "should_pass"),
    [
        ("success success", True),
        ("failure success", False),
        ("success failure", False),
        ("cancelled success", False),
        ("success cancelled", False),
        ("skipped success", False),
        ("success skipped", False),
        ("", False),
    ],
)
def test_aggregate_step_exit_status(
    tmp_path: Path, results: str, should_pass: bool
) -> None:
    """Runs the literal step body, so a skipped or cancelled needed job is red."""
    result = _run_step_script(
        _steps()[0]["run"],
        cwd=tmp_path,
        env={"PATH": os.environ.get("PATH", ""), "NEEDS_RESULTS": results},
    )
    assert (result.returncode == 0) is should_pass, result.stdout + result.stderr


def test_unit_matrix_shards_are_contiguous_and_all_run() -> None:
    strategy = _job(UNIT_JOB_ID)["strategy"]
    assert strategy["fail-fast"] is False
    assert strategy["matrix"] == {"shard": list(range(1, NUM_UNIT_SHARDS + 1))}
    run = _step(UNIT_STEP_NAME, UNIT_JOB_ID)["run"]
    assert f"{NUM_SHARDS_OPT} {JOB_TOTAL_EXPR}" in run
    assert f"{SHARD_INDEX_OPT} {SHARD_EXPR}" in run


def _resolved_argv(run: str) -> list[str]:
    """Shell tokens of a `run:` with GitHub expressions replaced by a stand-in."""
    return shlex.split(GITHUB_EXPR.sub("N", run))


def test_unit_argv_without_shard_and_coverage_flags_is_the_plain_suite() -> None:
    argv = _resolved_argv(_step(UNIT_STEP_NAME, UNIT_JOB_ID)["run"])
    plain: list[str] = []
    skip_next = False
    for arg in argv:
        if skip_next:
            skip_next = False
            continue
        if arg in SHARD_VALUE_FLAGS:
            skip_next = True
            continue
        if arg.startswith((REPORT_OPT, "--cov", INTEGRATION_FILES_FLAG)):
            continue
        plain.append(arg)
    assert plain == [
        "uv",
        "run",
        "pytest",
        "tests/",
        "-n",
        "logical",
        "--tb=short",
        "-m",
        "not integration",
    ], plain


def test_integration_step_runs_on_shard_one_after_the_unit_step() -> None:
    """The unit step writes the module list on the same runner, so the step must
    follow it; a condition no matrix entry meets would drop the tests silently."""
    step = _step(INTEGRATION_STEP_NAME, UNIT_JOB_ID)
    assert step["if"] == "matrix.shard == 1"
    assert 1 in _job(UNIT_JOB_ID)["strategy"]["matrix"]["shard"]
    names = [entry.get("name") for entry in _steps(UNIT_JOB_ID)]
    assert names.index(UNIT_STEP_NAME) < names.index(INTEGRATION_STEP_NAME)


def test_shard_flags_appear_only_in_the_unit_step() -> None:
    runs = {
        INTEGRATION_STEP_NAME: _step(INTEGRATION_STEP_NAME, UNIT_JOB_ID)["run"],
        PARTITION_STEP_NAME: _step(PARTITION_STEP_NAME)["run"],
        MACOS_JOB_ID: shlex.join(_macos_pytest_argv()),
    }
    for label, run in runs.items():
        # A substring match covers both `--flag value` and `--flag=value`.
        assert not any(flag in run for flag in SHARD_FLAGS), (label, run)


def test_shard_upload_is_strict_and_the_download_pattern_matches_it() -> None:
    collect = _step(COLLECT_STEP_NAME, UNIT_JOB_ID)["run"]
    assert collect == f"mv .coverage shard-data/coverage-{SHARD_EXPR}"
    unit_run = _step(UNIT_STEP_NAME, UNIT_JOB_ID)["run"]
    assert f"{REPORT_OPT}=shard-data/report-{SHARD_EXPR}.json" in unit_run

    upload = _step(UPLOAD_STEP_NAME, UNIT_JOB_ID)
    assert upload["with"]["path"] == "shard-data/"
    assert upload["with"]["if-no-files-found"] == "error"
    assert upload["with"]["overwrite"] is True
    artifact = str(upload["with"]["name"])
    assert SHARD_EXPR in artifact

    download = _step(DOWNLOAD_STEP_NAME)
    assert download["with"]["path"] == "shard-data"
    assert download["with"]["merge-multiple"] is True
    pattern = str(download["with"]["pattern"])
    for shard in _job(UNIT_JOB_ID)["strategy"]["matrix"]["shard"]:
        name = artifact.replace(SHARD_EXPR, str(shard))
        assert fnmatch.fnmatch(name, pattern), (name, pattern)


def test_partition_check_runs_before_the_combine_and_floors() -> None:
    names = [step.get("name") for step in _steps()]
    partition_at = names.index(PARTITION_STEP_NAME)
    assert partition_at < names.index(COMBINE_STEP_NAME) < names.index(FLOORS_STEP_NAME)
    assert "if" not in _step(PARTITION_STEP_NAME)
    assert "if" not in _step(COMBINE_STEP_NAME)
    run = _step(PARTITION_STEP_NAME)["run"]
    assert run.strip() == "uv run python -m tests._ci_shard_plugin shard-data"


BRANCH_PROBE_RELPATH = ".claude/scripts/branch_probe.py"
BRANCH_PROBE_SOURCE = (
    "import sys\nif sys.argv[1] == 'a':\n    x = 1\nelse:\n    x = 2\n"
)
# Nothing imports this one: it must count as missed, not vanish from the report.
UNIMPORTED_RELPATH = ".claude/scripts/never_imported.py"
# Shard 1 executes lines 1-3 of the branch probe, shard 2 lines 1-2 and 5.
SHARD_RUNS = (("1", "a"), ("2", "b"))


def _combine_env() -> dict[str, str]:
    """An outer `COVERAGE_FILE` would redirect the inner coverage runs."""
    env = _clean_git_env()
    env.pop("COVERAGE_FILE", None)
    return env


def _write_shard_data(repo: Path, env: dict[str, str]) -> None:
    """`shard-data/` as the download leaves it: a report and real data per shard."""
    probe = repo / BRANCH_PROBE_RELPATH
    probe.parent.mkdir(parents=True)
    probe.write_text(BRANCH_PROBE_SOURCE)
    (repo / UNIMPORTED_RELPATH).write_text(PROBE_SOURCE)
    shard_data = repo / "shard-data"
    shard_data.mkdir()
    for shard, branch in SHARD_RUNS:
        (shard_data / f"report-{shard}.json").write_text("{}")
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "coverage",
                "run",
                f"--data-file=shard-data/coverage-{shard}",
                "--source=.claude/scripts",
                BRANCH_PROBE_RELPATH,
                branch,
            ],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert run.returncode == 0, run.stdout + run.stderr


def _run_combine_step(
    repo: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """The step's literal script, with `uv run` swapped for this interpreter
    (`uv` is a guarded launch in this suite)."""
    script = _step(COMBINE_STEP_NAME)["run"].replace(
        "uv run coverage", f"{shlex.quote(sys.executable)} -m coverage"
    )
    return _run_step_script(script, cwd=repo, env=env)


def test_combine_step_merges_shard_data_into_one_report(
    make_git_repo: Callable[..., Path],
) -> None:
    """Run the combine step's own script against real shard coverage data.

    Each shard covers a different branch of a `.claude/scripts` file, so only the
    combined data covers every executable line. A job with no `--cov` writes one
    `<source>`, so the XML must still map each script onto its repo path.
    """
    repo = make_git_repo("repo").resolve()
    env = _combine_env()
    _write_shard_data(repo, env)

    combine = _run_combine_step(repo, env)

    assert combine.returncode == 0, combine.stdout + combine.stderr
    _assert_diff_cover_resolves(repo, "coverage.xml", BRANCH_PROBE_RELPATH, 0)
    _assert_diff_cover_resolves(
        repo, "coverage.xml", UNIMPORTED_RELPATH, DIFF_COVER_FAIL_EXIT
    )


@pytest.mark.parametrize(
    "damage",
    [None, b"", b"not a coverage database"],
    ids=["missing", "empty", "corrupt"],
)
def test_combine_step_fails_when_a_shard_coverage_file_is_unusable(
    make_git_repo: Callable[..., Path], damage: bytes | None
) -> None:
    """One good shard is enough for `coverage combine` to succeed, so the step
    itself must notice that another shard's data was left out."""
    repo = make_git_repo("repo").resolve()
    env = _combine_env()
    _write_shard_data(repo, env)
    broken = repo / "shard-data" / "coverage-2"
    if damage is None:
        broken.unlink()
    else:
        broken.write_bytes(damage)

    combine = _run_combine_step(repo, env)

    output = combine.stdout + combine.stderr
    assert combine.returncode != 0, output
    assert "::error::" in combine.stdout, output
    assert "shard-data/coverage-2" in combine.stdout, output
    assert not (repo / "coverage.xml").exists(), output
