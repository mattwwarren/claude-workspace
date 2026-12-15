"""Guard tests for `.github/workflows/release-tag.yml` (#1531).

Later groups (C-F) cover steps added or left untested since; Group F (#1626)
drives the `gh`-calling release steps through a recording `gh` shim. The
original two concerns:

* the pre-existing `guard` step's decision chain (match / loud-fail /
  silent-skip), which had zero coverage despite being the single point where
  a mis-shaped `chore(release):` subject is supposed to fail loudly; and
* the new `version-drift-warning` step, which turns the silent-skip arm into
  an observable one — if `pyproject.toml`'s version has moved past the latest
  tag on a push whose subject was *not* recognized as a release commit, the
  release very likely failed to tag and nobody found out.

Structure mirrors `test_pr_events_workflow.py`: Group A does `yaml.safe_load`
plus shape/index assertions, Group B executes the literal `run:` blocks via
`subprocess.run(["/bin/bash", "-c", ...])`.  Unlike that file, these scripts
call real `git` subcommands, so they need a real repo: `_repo_with_remote`
builds one on the `make_git_repo` fixture plus the separate-bare-origin shape
from `tests/test_worktree_lifecycle.py`'s
`test_new_branch_base_is_origin_main_not_operator_head`.  A bare remote (not a
self-remote) is required because
`test_warn_step_only_reads_pyproject_and_remote_tags_not_local_tags` must
plant a local tag that diverges from the pushed tag set, which a shared ref
store cannot represent.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from tests._shared.git_repos import _clean_git_env, git_in
from tests._shared.workflow_text import _load_workflow, _norm, _on_block
from tests._tool_fakes import (
    assert_gh_calls,
    gh_calls,
    shim_env,
    stub_gh_api,
    stub_gh_issue_list,
    stub_gh_recording,
)

pytestmark = pytest.mark.release_cut

ROOT = Path(__file__).parent.parent
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "release-tag.yml"
JOB = "tag-release"
GUARD_STEP_ID = "guard"
WARN_STEP_ID = "version-drift-warning"
CHECKPOINT_STEP_ID = "notes-checkpoint"
CLOSE_DRIFT_STEP_ID = "close-drift-issues"
WARNING_PREFIX = "::warning::"
ERROR_PREFIX = "::error::"
PIPEFAIL_SHELL_FLAGS = ("-eo", "pipefail")


def _workflow() -> dict[Any, Any]:
    workflow: dict[Any, Any] = yaml.safe_load(WORKFLOW_PATH.read_text())
    return workflow


def _steps() -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = _workflow()["jobs"][JOB]["steps"]
    return steps


def _step_index(step_id: str) -> int:
    for index, step in enumerate(_steps()):
        if step.get("id") == step_id:
            return index
    msg = f"No step with id {step_id!r} in {WORKFLOW_PATH}"
    raise AssertionError(msg)


def _step(step_id: str) -> dict[str, Any]:
    return _steps()[_step_index(step_id)]


def _script(step_id: str) -> str:
    script: str = _step(step_id)["run"]
    return script


def _repo_with_remote(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    *,
    head_subject: str,
    pyproject_version: str,
    remote_tags: list[str],
) -> Path:
    """Working repo plus a genuinely separate bare `origin` carrying the tags.

    Tags are created locally, pushed, then deleted locally, so the working
    copy's own tag namespace stays empty and `git ls-remote` is the only way
    to see them.
    """
    repo = make_git_repo("workspace")
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "cw"\nversion = "{pyproject_version}"\n',
        encoding="utf-8",
    )
    git_in(repo, "add", "pyproject.toml")
    git_in(repo, "commit", "-m", head_subject)

    origin = tmp_path / "origin.git"
    origin.mkdir()
    git_in(origin, "init", "--bare", "-b", "main")
    git_in(repo, "remote", "add", "origin", str(origin))
    git_in(repo, "push", "origin", "main")

    for tag in remote_tags:
        git_in(repo, "tag", tag)
        git_in(repo, "push", "origin", tag)
        git_in(repo, "tag", "-d", tag)

    return repo


def _run_step(
    step_id: str,
    repo: Path,
    extra_env: dict[str, str] | None = None,
    *,
    expressions: dict[str, str] | None = None,
    shell_flags: tuple[str, ...] = PIPEFAIL_SHELL_FLAGS,
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    """Run a step's literal `run:` block in `repo`; return result + outputs.

    `extra_env` stands in for the step's `env:` block, which the literal
    `run:` text cannot supply on its own (see the checkpoint tests below).
    `expressions` and `shell_flags` are forwarded to `_run_script`.
    """
    return _run_script(
        _script(step_id),
        repo,
        extra_env,
        expressions=expressions,
        shell_flags=shell_flags,
    )


def _declared_shell_flags(step_id: str) -> tuple[str, ...]:
    """The bash flags the runner gives this step, from its `shell:` key.

    An unset `shell:` runs `bash -e`; `shell: bash` adds `-o pipefail`.
    """
    return PIPEFAIL_SHELL_FLAGS if _step(step_id).get("shell") == "bash" else ("-e",)


def _run_script(
    script: str,
    repo: Path,
    extra_env: dict[str, str] | None = None,
    *,
    expressions: dict[str, str] | None = None,
    shell_flags: tuple[str, ...] = PIPEFAIL_SHELL_FLAGS,
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    """Run a literal `run:` script in `repo`; return result + `$GITHUB_OUTPUT`.

    `expressions` maps each literal `${{ ... }}` token to the value GitHub
    Actions would interpolate server-side before bash sees the script (plain
    bash rejects the raw token as a "bad substitution"). Every token must be
    covered: a leftover `${{` fails loudly rather than running a script that
    differs from what the runner executes.
    """
    for token, value in (expressions or {}).items():
        script = script.replace(token, value)
    assert "${{" not in script, f"unsubstituted expression left in script: {script}"
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".env") as handle:
        output_path = Path(handle.name)
    try:
        env = {
            **_clean_git_env(),
            "GITHUB_OUTPUT": str(output_path),
            **(extra_env or {}),
        }
        result = subprocess.run(
            # The default flags are `shell: bash`'s, stricter than the runner's
            # unset-shell default (`bash -e`), so a mid-pipeline failure cannot
            # hide here (#1531). A test about a step's own failure behaviour
            # passes `_declared_shell_flags` instead.
            ["/bin/bash", *shell_flags, "-c", script],
            cwd=str(repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        outputs: dict[str, str] = {}
        for line in output_path.read_text().splitlines():
            if "=" in line:
                key, _, value = line.partition("=")
                outputs[key] = value
        return result, outputs
    finally:
        output_path.unlink(missing_ok=True)


# --- Group A: YAML shape ---


def test_guard_step_precedes_warn_step() -> None:
    assert _step_index(GUARD_STEP_ID) < _step_index(WARN_STEP_ID)


def test_warn_step_gated_on_match_false() -> None:
    assert "steps.guard.outputs.match == 'false'" in _step(WARN_STEP_ID)["if"]


def test_warn_step_does_not_gate_on_dry_run() -> None:
    # Read-only/advisory by construction, so unlike the tag/release-creation
    # steps it must still report during a dry run.
    assert "dry_run" not in _step(WARN_STEP_ID)["if"]


# --- Group B: literal shell exercise ---


def test_guard_valid_chore_release_subject_matches(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
) -> None:
    repo = _repo_with_remote(
        make_git_repo,
        tmp_path,
        head_subject="chore(release): bump version to 1.24.1",
        pyproject_version="1.24.1",
        remote_tags=[],
    )
    result, outputs = _run_step(GUARD_STEP_ID, repo)
    assert result.returncode == 0, result.stderr
    assert outputs["match"] == "true"
    assert outputs["version"] == "1.24.1"


def test_guard_chore_release_bad_version_still_hard_fails(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
) -> None:
    repo = _repo_with_remote(
        make_git_repo,
        tmp_path,
        head_subject="chore(release): oops",
        pyproject_version="1.24.1",
        remote_tags=[],
    )
    result, outputs = _run_step(GUARD_STEP_ID, repo)
    assert result.returncode == 1
    assert ERROR_PREFIX in result.stdout + result.stderr
    assert "match" not in outputs


def test_guard_non_release_subject_match_false(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """R7 item 5's other half: the guard itself, not just the warn step.

    The warn-step tests below prove the warn script stays silent on an
    ordinary merge, but none of them ever invoke the guard step itself for
    that subject -- so a regression that made the guard start matching
    ordinary commits would go undetected. Close that loop directly.
    """
    repo = _repo_with_remote(
        make_git_repo,
        tmp_path,
        head_subject="merge widget refactor",
        pyproject_version="1.24.0",
        remote_tags=["v1.24.0"],
    )
    result, outputs = _run_step(GUARD_STEP_ID, repo)
    assert result.returncode == 0, result.stderr
    assert outputs["match"] == "false"


def test_warn_no_warning_when_pyproject_matches_latest_tag(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
) -> None:
    repo = _repo_with_remote(
        make_git_repo,
        tmp_path,
        head_subject="merge widget refactor",
        pyproject_version="1.24.0",
        remote_tags=["v1.24.0"],
    )
    result, _outputs = _run_step(WARN_STEP_ID, repo)
    assert result.returncode == 0, result.stderr
    assert WARNING_PREFIX not in result.stdout + result.stderr


def test_warn_emits_when_pyproject_ahead_of_latest_tag(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """The case the whole ticket exists for: bump landed, tagging never fired."""
    repo = _repo_with_remote(
        make_git_repo,
        tmp_path,
        head_subject="merge widget refactor",
        pyproject_version="1.24.1",
        remote_tags=["v1.24.0"],
    )
    result, _outputs = _run_step(WARN_STEP_ID, repo)
    assert result.returncode == 0, result.stderr
    assert WARNING_PREFIX in result.stdout
    assert "1.24.1" in result.stdout
    assert "v1.24.0" in result.stdout


def test_warn_skips_cleanly_with_no_tags_yet(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
) -> None:
    repo = _repo_with_remote(
        make_git_repo,
        tmp_path,
        head_subject="merge widget refactor",
        pyproject_version="1.24.1",
        remote_tags=[],
    )
    result, _outputs = _run_step(WARN_STEP_ID, repo)
    assert result.returncode == 0, result.stderr
    assert WARNING_PREFIX not in result.stdout + result.stderr


def test_warn_step_only_reads_pyproject_and_remote_tags_not_local_tags(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A local-only tag must not be mistaken for the latest released version.

    The runner's default shallow `actions/checkout` populates no tags at all,
    so `git tag --list` is not merely a different answer here -- it is empty
    in production. Pin the `ls-remote` contract.
    """
    repo = _repo_with_remote(
        make_git_repo,
        tmp_path,
        head_subject="merge widget refactor",
        pyproject_version="1.24.0",
        remote_tags=["v1.24.0"],
    )
    git_in(repo, "tag", "v2.0.0")

    result, _outputs = _run_step(WARN_STEP_ID, repo)
    assert result.returncode == 0, result.stderr
    assert WARNING_PREFIX not in result.stdout + result.stderr
    assert "v2.0.0" not in result.stdout


# --- Group C: release-notes checkpoint (#1609) ---
#
# The checkpoint step reads its inputs from `env:` (not inline `${{ }}`
# interpolation), so these tests can drive all five branches of its
# conditional by injecting VERSION / EXISTS / NOTES_FOUND directly.  Each
# test owns its own `$GITHUB_STEP_SUMMARY` file (`_run_checkpoint`) because
# `_run_step` deliberately does not -- the seven guard/warn call sites above
# must stay untouched.

CHECKPOINT_VERSION = "1.24.1"
NOTES_TEXT = "### Fixed\n\n- Surface discarded release notes (#1609)\n"
DISCARDED_HEADING = f"#### Discarded CHANGELOG notes for v{CHECKPOINT_VERSION}"
SUMMARY_HEADER = f"### Release notes checkpoint: v{CHECKPOINT_VERSION}"
UNEXPECTED_STATE = "unknown"

EXISTS_AND_NOTES_WARNING = (
    f"::warning::Release v{CHECKPOINT_VERSION} already existed when this run "
    "reached release creation. The CHANGELOG-derived notes this run extracted "
    "were not applied to the release body — verify the published notes for "
    f"v{CHECKPOINT_VERSION}."
)
EXISTS_AND_NOTES_NOTICE = (
    "The release already existed when this run reached release creation, so "
    "the CHANGELOG-derived notes this run extracted were not applied to the "
    "release body. Verify the published notes for "
    f"v{CHECKPOINT_VERSION} match CHANGELOG.md."
)
EXISTS_NO_NOTES_WARNING = (
    f"::warning::Release v{CHECKPOINT_VERSION} already existed when this run "
    "reached release creation — this run took no release-creation action. No "
    f"CHANGELOG section was found for v{CHECKPOINT_VERSION} either; verify the "
    "published release notes directly."
)
NO_NOTES_WARNING = (
    f"::warning::No CHANGELOG section found for v{CHECKPOINT_VERSION} "
    f"(expected heading '## [{CHECKPOINT_VERSION}] — <date>'). Release "
    f"v{CHECKPOINT_VERSION} shipped with autogenerated (--generate-notes) "
    "notes instead of CHANGELOG content."
)
SHIPPED_NOTICE = (
    f"CHANGELOG-derived notes for v{CHECKPOINT_VERSION} shipped as the release body."
)
UNEXPECTED_STATE_WARNING = (
    "::warning::Unexpected release-notes-checkpoint state "
    f"(exists={UNEXPECTED_STATE}, notes_found={UNEXPECTED_STATE}) for "
    f"v{CHECKPOINT_VERSION} — verify the published release manually."
)


def _runner_temp(tmp_path: Path, notes: str | None) -> Path:
    """A `$RUNNER_TEMP` dir; `notes=None` leaves `changelog-notes.txt` absent."""
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    if notes is not None:
        (runner_temp / "changelog-notes.txt").write_text(notes, encoding="utf-8")
    return runner_temp


def _run_checkpoint(
    repo: Path, extra_env: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the checkpoint step with a caller-owned `$GITHUB_STEP_SUMMARY`.

    Returns the process result plus the summary file's accumulated text.
    """
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".md") as handle:
        summary_path = Path(handle.name)
    try:
        result, _outputs = _run_step(
            CHECKPOINT_STEP_ID,
            repo,
            extra_env={"GITHUB_STEP_SUMMARY": str(summary_path), **extra_env},
        )
        return result, summary_path.read_text()
    finally:
        summary_path.unlink(missing_ok=True)


def _checkpoint_env(runner_temp: Path, exists: str, notes_found: str) -> dict[str, str]:
    return {
        "VERSION": CHECKPOINT_VERSION,
        "EXISTS": exists,
        "NOTES_FOUND": notes_found,
        "RUNNER_TEMP": str(runner_temp),
    }


def test_checkpoint_exists_true_notes_found_true_emits_content_and_warning(
    tmp_path: Path,
) -> None:
    """The case the ticket exists for: notes were extracted, then discarded.

    Naming the file in the log is not enough -- the runner's `$RUNNER_TEMP` is
    gone by the time anyone reads the run, so the notes text itself has to
    land in the job summary or it is unrecoverable.
    """
    runner_temp = _runner_temp(tmp_path, NOTES_TEXT)
    result, summary = _run_checkpoint(
        tmp_path, _checkpoint_env(runner_temp, "true", "true")
    )
    assert result.returncode == 0, result.stderr
    assert EXISTS_AND_NOTES_WARNING in result.stdout
    assert EXISTS_AND_NOTES_NOTICE in summary
    assert DISCARDED_HEADING in summary
    assert NOTES_TEXT in summary


def test_checkpoint_exists_true_notes_found_false_warning_byte_identical(
    tmp_path: Path,
) -> None:
    runner_temp = _runner_temp(tmp_path, NOTES_TEXT)
    result, summary = _run_checkpoint(
        tmp_path, _checkpoint_env(runner_temp, "true", "false")
    )
    assert result.returncode == 0, result.stderr
    assert EXISTS_NO_NOTES_WARNING in result.stdout
    # A populated notes file must not leak into a branch that never extracted one.
    assert DISCARDED_HEADING not in summary
    assert NOTES_TEXT not in summary


def test_checkpoint_notes_found_false_exists_false_warning_byte_identical(
    tmp_path: Path,
) -> None:
    runner_temp = _runner_temp(tmp_path, NOTES_TEXT)
    result, summary = _run_checkpoint(
        tmp_path, _checkpoint_env(runner_temp, "false", "false")
    )
    assert result.returncode == 0, result.stderr
    assert NO_NOTES_WARNING in result.stdout
    assert DISCARDED_HEADING not in summary


def test_checkpoint_exists_false_notes_found_true_no_warning_no_new_content(
    tmp_path: Path,
) -> None:
    """The happy path: notes shipped as the release body, nothing to surface."""
    runner_temp = _runner_temp(tmp_path, NOTES_TEXT)
    result, summary = _run_checkpoint(
        tmp_path, _checkpoint_env(runner_temp, "false", "true")
    )
    assert result.returncode == 0, result.stderr
    assert WARNING_PREFIX not in result.stdout + result.stderr
    assert summary.splitlines() == [SUMMARY_HEADER, SHIPPED_NOTICE]


def test_checkpoint_unexpected_state_warning_byte_identical(tmp_path: Path) -> None:
    runner_temp = _runner_temp(tmp_path, NOTES_TEXT)
    result, summary = _run_checkpoint(
        tmp_path,
        _checkpoint_env(runner_temp, UNEXPECTED_STATE, UNEXPECTED_STATE),
    )
    assert result.returncode == 0, result.stderr
    assert UNEXPECTED_STATE_WARNING in result.stdout
    assert DISCARDED_HEADING not in summary


def test_checkpoint_missing_notes_file_no_bare_heading(tmp_path: Path) -> None:
    """`notes_found=true` with no file on disk must not emit an empty section."""
    runner_temp = _runner_temp(tmp_path, None)
    result, summary = _run_checkpoint(
        tmp_path, _checkpoint_env(runner_temp, "true", "true")
    )
    assert result.returncode == 0, result.stderr
    assert EXISTS_AND_NOTES_NOTICE in summary
    assert EXISTS_AND_NOTES_WARNING in result.stdout
    assert DISCARDED_HEADING not in summary


def test_checkpoint_empty_notes_file_no_bare_heading(tmp_path: Path) -> None:
    runner_temp = _runner_temp(tmp_path, "")
    result, summary = _run_checkpoint(
        tmp_path, _checkpoint_env(runner_temp, "true", "true")
    )
    assert result.returncode == 0, result.stderr
    assert EXISTS_AND_NOTES_NOTICE in summary
    assert EXISTS_AND_NOTES_WARNING in result.stdout
    assert DISCARDED_HEADING not in summary


# --- Group D: dispatch-drift closer (#1799) ---
#
# `dispatch-guard.yml` opens `dispatch-drift` issues; only `release.yml`'s
# manual-tag path ever closed them, so the automated path this workflow owns
# left them open forever. The steps below pin the closer's placement, its
# gate, the `issues: write` grant it needs, and the literal shell it runs.

DRY_RUN_SUMMARY_NAME = "Dry-run summary"
WARN_STEP_NAME = "Warn if dispatch-drift closer failed"
DRIFT_LABEL = "dispatch-drift"
CLOSE_RELEASE_TAG = "v1.33.0"
CLOSE_COMMENT = (
    f"Closed by release {CLOSE_RELEASE_TAG} — "
    "dispatch/reconcile/spawn changes are now shipped."
)
NO_DRIFT_LINE = "No open dispatch-drift issues — WOULD close 0 issues"
DISPATCH_DRIFT_AUTO_MARKER = "<!-- dispatch-guard-auto -->"
DISPATCH_DRIFT_AUTO_AUTHOR = "app/github-actions"
DISPATCH_DRIFT_LEGACY_MARKER = (
    "Opened automatically by the [Dispatch Guard workflow]"
    "(/.github/workflows/dispatch-guard.yml). Closes when a release tag is pushed."
)


def _step_index_by_name(name: str) -> int:
    for index, step in enumerate(_steps()):
        if step.get("name") == name:
            return index
    msg = f"No step named {name!r} in {WORKFLOW_PATH}"
    raise AssertionError(msg)


def test_close_drift_step_is_inserted_between_checkpoint_and_dry_run_summary() -> None:
    steps = _steps()
    assert _step_index(CHECKPOINT_STEP_ID) + 1 == _step_index(CLOSE_DRIFT_STEP_ID)
    assert steps[-1]["name"] == DRY_RUN_SUMMARY_NAME


def test_warn_step_is_inserted_between_close_drift_and_dry_run_summary() -> None:
    steps = _steps()
    assert _step_index(CLOSE_DRIFT_STEP_ID) + 1 == _step_index_by_name(WARN_STEP_NAME)
    assert _step_index_by_name(WARN_STEP_NAME) + 1 == len(steps) - 1
    assert steps[-1]["name"] == DRY_RUN_SUMMARY_NAME


def test_warn_step_gated_on_close_drift_failure() -> None:
    """`continue-on-error` on the closer step means its failure is otherwise
    invisible behind a green job — this step is the only surfaced signal."""
    step = next(s for s in _steps() if s.get("name") == WARN_STEP_NAME)
    assert step["if"] == "steps.close-drift-issues.outcome == 'failure'"


def test_warn_step_emits_warning_annotation() -> None:
    step = next(s for s in _steps() if s.get("name") == WARN_STEP_NAME)
    assert "::warning::" in step["run"]


def test_close_drift_step_gated_on_match_true_and_not_dry_run() -> None:
    condition = _step(CLOSE_DRIFT_STEP_ID)["if"]
    assert "steps.guard.outputs.match == 'true'" in condition
    assert "inputs.dry_run != true" in condition


def test_close_drift_step_skips_an_automatic_rerun_of_a_published_release() -> None:
    """The whole condition is pinned: turning either leading `&&` into `||`
    would let a matching release commit close issues on an automatic rerun."""
    condition = _norm(_step(CLOSE_DRIFT_STEP_ID)["if"])
    assert condition == _norm(
        f"{MATCH_TRUE_GATE} && {NOT_DRY_RUN_GATE} && "
        f"({MANUAL_DISPATCH_GATE} || {RELEASE_NOT_EXISTS_GATE})"
    )


def test_close_drift_step_tags_release_from_guard_output_not_ref_name() -> None:
    """`release.yml` can use `github.ref_name`; this workflow cannot.

    That workflow triggers on `push: tags: ['v*']`, so its `github.ref_name`
    genuinely is the tag. Here the trigger is a push to `main` (or a manual
    dispatch), where `github.ref_name` is a branch — the tag only exists as
    `v` + the guard step's parsed version.
    """
    release_tag = _step(CLOSE_DRIFT_STEP_ID)["env"]["RELEASE_TAG"]
    assert release_tag == "v${{ steps.guard.outputs.version }}"
    assert "github.ref_name" not in release_tag


def test_permissions_grant_issues_write_alongside_contents_write() -> None:
    # Closing an issue needs `issues: write`, and a manual dispatch reads the CI
    # result with `actions: read` (#4349). The workflow-level block stays at
    # `contents: read` and only this job widens it.
    assert _workflow()["jobs"][JOB]["permissions"] == {
        "actions": "read",
        "contents": "write",
        "issues": "write",
    }
    assert _workflow()["permissions"] == {"contents": "read"}


def _close_calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "gh-calls.log"
    return log.read_text().splitlines() if log.exists() else []


def test_close_drift_step_closes_marker_and_legacy_issues_not_human_labels(
    tmp_path: Path,
) -> None:
    list_json = json.dumps(
        [
            {
                "number": 101,
                "body": f"{DISPATCH_DRIFT_AUTO_MARKER}\n",
                "author": {"login": DISPATCH_DRIFT_AUTO_AUTHOR},
            },
            {
                "number": 202,
                "body": f"Human-applied label\n{DISPATCH_DRIFT_AUTO_MARKER}",
                "author": {"login": "human-user"},
            },
            {
                "number": 303,
                "body": DISPATCH_DRIFT_LEGACY_MARKER,
                "author": {"login": DISPATCH_DRIFT_AUTO_AUTHOR},
            },
        ]
    )
    fake_bin = stub_gh_issue_list(
        tmp_path,
        author=DISPATCH_DRIFT_AUTO_AUTHOR,
        other_calls="log",
        list_json=list_json,
    )
    result, _outputs = _run_step(
        CLOSE_DRIFT_STEP_ID,
        tmp_path,
        extra_env={
            "RELEASE_TAG": CLOSE_RELEASE_TAG,
            "DISPATCH_DRIFT_AUTO_MARKER": DISPATCH_DRIFT_AUTO_MARKER,
            "DISPATCH_DRIFT_LEGACY_MARKER": DISPATCH_DRIFT_LEGACY_MARKER,
            "PATH": f"{fake_bin}:/usr/bin:/bin",
        },
    )
    assert result.returncode == 0, result.stderr
    assert _close_calls(tmp_path) == [
        f"issue close 101 --comment {CLOSE_COMMENT}",
        f"issue close 303 --comment {CLOSE_COMMENT}",
    ]


def test_close_drift_step_closes_nothing_when_no_drift_issues_open(
    tmp_path: Path,
) -> None:
    """An empty issue list must be a clean no-op, not a failed step.

    `run:` blocks execute under `-eo pipefail`, so a mis-shaped pipeline here
    would fail the whole job on the ordinary case (most releases close zero
    drift issues) rather than on the rare one.
    """
    fake_bin = stub_gh_issue_list(
        tmp_path, author=DISPATCH_DRIFT_AUTO_AUTHOR, other_calls="log", list_json="[]"
    )
    result, _outputs = _run_step(
        CLOSE_DRIFT_STEP_ID,
        tmp_path,
        extra_env={
            "RELEASE_TAG": CLOSE_RELEASE_TAG,
            "DISPATCH_DRIFT_AUTO_MARKER": DISPATCH_DRIFT_AUTO_MARKER,
            "DISPATCH_DRIFT_LEGACY_MARKER": DISPATCH_DRIFT_LEGACY_MARKER,
            "PATH": f"{fake_bin}:/usr/bin:/bin",
        },
    )
    assert result.returncode == 0, result.stderr
    assert _close_calls(tmp_path) == []


def test_close_drift_step_fails_when_listing_drift_issues_fails(
    tmp_path: Path,
) -> None:
    """A failed listing must fail the step, or the warning step never runs and
    a rerun skips the closer."""
    fake_bin = stub_gh_recording(tmp_path, other_exit=4)
    result, _outputs = _run_step(
        CLOSE_DRIFT_STEP_ID,
        tmp_path,
        shim_env(
            fake_bin,
            RELEASE_TAG=CLOSE_RELEASE_TAG,
            DISPATCH_DRIFT_LABEL=DRIFT_LABEL,
            DISPATCH_DRIFT_AUTO_MARKER=DISPATCH_DRIFT_AUTO_MARKER,
            DISPATCH_DRIFT_LEGACY_MARKER=DISPATCH_DRIFT_LEGACY_MARKER,
        ),
        shell_flags=_declared_shell_flags(CLOSE_DRIFT_STEP_ID),
    )
    assert result.returncode != 0
    assert [call[:2] for call in gh_calls(fake_bin)] == [["issue", "list"]]


def test_close_drift_step_queries_only_open_drift_labelled_issues() -> None:
    """The query is repo-global, so its filters are the only blast-radius guard."""
    script = _script(CLOSE_DRIFT_STEP_ID)
    assert '--label "$DISPATCH_DRIFT_LABEL"' in script
    assert "--state open" in script


def test_close_drift_step_queries_number_and_body_fields() -> None:
    script = _script(CLOSE_DRIFT_STEP_ID)
    assert "--app github-actions" in script
    assert "--limit 1000" in script
    assert "--json number,body" in script


def test_close_drift_step_jq_filters_on_automation_marker() -> None:
    script = _script(CLOSE_DRIFT_STEP_ID)
    assert "contains(" in script
    assert "$DISPATCH_DRIFT_AUTO_MARKER" in script
    assert "$DISPATCH_DRIFT_LEGACY_MARKER" in script


def test_job_declares_dispatch_drift_label_once_for_both_consumers() -> None:
    """Single source of truth: the close step and the dry-run summary both
    read `$DISPATCH_DRIFT_LABEL` from job-level `env:` rather than each
    hardcoding the literal, so relabeling can't desync one from the other."""
    assert _workflow()["jobs"][JOB]["env"]["DISPATCH_DRIFT_LABEL"] == DRIFT_LABEL
    assert '--label "$DISPATCH_DRIFT_LABEL"' in _script(CLOSE_DRIFT_STEP_ID)
    assert '--label "$DISPATCH_DRIFT_LABEL"' in _dry_run_summary_script()


def test_job_declares_dispatch_drift_marker_once_for_both_consumers() -> None:
    assert (
        _workflow()["jobs"][JOB]["env"]["DISPATCH_DRIFT_AUTO_MARKER"]
        == DISPATCH_DRIFT_AUTO_MARKER
    )
    assert (
        _workflow()["jobs"][JOB]["env"]["DISPATCH_DRIFT_LEGACY_MARKER"]
        == DISPATCH_DRIFT_LEGACY_MARKER
    )
    assert "$DISPATCH_DRIFT_AUTO_MARKER" in _script(CLOSE_DRIFT_STEP_ID)
    assert "$DISPATCH_DRIFT_LEGACY_MARKER" in _script(CLOSE_DRIFT_STEP_ID)
    assert "$DISPATCH_DRIFT_AUTO_MARKER" in _dry_run_summary_script()
    assert "$DISPATCH_DRIFT_LEGACY_MARKER" in _dry_run_summary_script()


def test_close_drift_step_has_continue_on_error() -> None:
    """The tag/release are already shipped by earlier steps in this job; a
    transient gh API hiccup while closing housekeeping issues afterward
    shouldn't flip an otherwise-successful release job red."""
    assert _step(CLOSE_DRIFT_STEP_ID)["continue-on-error"] is True


def _dry_run_summary_script() -> str:
    step = next(s for s in _steps() if s.get("name") == DRY_RUN_SUMMARY_NAME)
    script: str = step["run"]
    return script


def _render_dry_run_summary(
    *,
    match: str,
    version: str,
    tag_exists: str,
    release_exists: str,
    notes_found: str,
    ci_green: str = "true",
    tag_target_ok: str = "",
) -> str:
    """Substitute the step's `${{ }}` tokens with literal values.

    Unlike every other step exercised in this file, "Dry-run summary" reads
    its inputs through inline `${{ steps.X.outputs.Y }}` interpolation, which
    GitHub Actions replaces server-side *before* bash ever sees the script.
    Plain bash would choke on the literal tokens ("bad substitution"), so the
    substitution has to be reproduced here. `ci_green` is the `ci-status`
    output; a dispatch that never reached that step reads as an empty string.
    """
    script = _dry_run_summary_script()
    for token, value in (
        ("${{ steps.guard.outputs.match }}", match),
        ("${{ steps.guard.outputs.version }}", version),
        ("${{ steps.tag.outputs.exists }}", tag_exists),
        ("${{ steps.release.outputs.exists }}", release_exists),
        ("${{ steps.changelog.outputs.notes_found }}", notes_found),
        ("${{ steps.ci-status.outputs.green }}", ci_green),
        ("${{ steps.tag-target.outputs.ok }}", tag_target_ok),
    ):
        script = script.replace(token, value)
    assert "${{" not in script, f"unsubstituted expression left in script: {script}"
    return script


def _run_dry_run_summary(
    fake_bin: Path,
    *,
    match: str = "true",
    tag_exists: str = "true",
    release_exists: str = "true",
    ci_green: str = "true",
    tag_target_ok: str = "",
) -> subprocess.CompletedProcess[str]:
    script = _render_dry_run_summary(
        match=match,
        version="1.33.0",
        tag_exists=tag_exists,
        release_exists=release_exists,
        notes_found="true",
        ci_green=ci_green,
        tag_target_ok=tag_target_ok,
    )
    return subprocess.run(
        ["/bin/bash", "-eo", "pipefail", "-c", script],
        env={
            **_clean_git_env(),
            "DISPATCH_DRIFT_LABEL": DRIFT_LABEL,
            "DISPATCH_DRIFT_AUTO_MARKER": DISPATCH_DRIFT_AUTO_MARKER,
            "DISPATCH_DRIFT_LEGACY_MARKER": DISPATCH_DRIFT_LEGACY_MARKER,
            "PATH": f"{fake_bin}:/usr/bin:/bin",
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def test_dry_run_summary_reports_would_close_open_drift_issues(tmp_path: Path) -> None:
    fake_bin = stub_gh_issue_list(
        tmp_path,
        author=DISPATCH_DRIFT_AUTO_AUTHOR,
        other_calls="log",
        list_json=json.dumps(
            [
                {
                    "number": 101,
                    "body": DISPATCH_DRIFT_AUTO_MARKER,
                    "author": {"login": DISPATCH_DRIFT_AUTO_AUTHOR},
                },
                {
                    "number": 202,
                    "body": DISPATCH_DRIFT_LEGACY_MARKER,
                    "author": {"login": DISPATCH_DRIFT_AUTO_AUTHOR},
                },
            ]
        ),
    )
    result = _run_dry_run_summary(fake_bin)
    assert result.returncode == 0, result.stderr
    assert "WOULD close 2 open dispatch-drift issue(s): #101 #202" in result.stdout


def test_dry_run_summary_reports_zero_when_no_drift_issues_open(
    tmp_path: Path,
) -> None:
    fake_bin = stub_gh_issue_list(
        tmp_path, author=DISPATCH_DRIFT_AUTO_AUTHOR, other_calls="log", list_json="[]"
    )
    result = _run_dry_run_summary(fake_bin)
    assert result.returncode == 0, result.stderr
    assert NO_DRIFT_LINE in result.stdout


def test_dry_run_summary_would_close_count_excludes_non_marker_issues(
    tmp_path: Path,
) -> None:
    fake_bin = stub_gh_issue_list(
        tmp_path,
        author=DISPATCH_DRIFT_AUTO_AUTHOR,
        other_calls="log",
        list_json=json.dumps(
            [
                {
                    "number": 101,
                    "body": DISPATCH_DRIFT_AUTO_MARKER,
                    "author": {"login": DISPATCH_DRIFT_AUTO_AUTHOR},
                },
                {
                    "number": 202,
                    "body": f"Human-applied label\n{DISPATCH_DRIFT_AUTO_MARKER}",
                    "author": {"login": "human-user"},
                },
            ]
        ),
    )
    result = _run_dry_run_summary(fake_bin)
    assert result.returncode == 0, result.stderr
    assert "WOULD close 1 open dispatch-drift issue(s): #101" in result.stdout


def test_dry_run_summary_never_closes_anything(tmp_path: Path) -> None:
    """The dry-run arm must stay read-only: `gh issue list`, never `close`.

    The query is un-scoped (every open `dispatch-drift` issue in the repo),
    so a `close` reachable from the dry-run path would sweep real issues on a
    run whose entire contract is "change nothing".
    """
    script = _dry_run_summary_script()
    assert "gh issue list" in script
    assert "gh issue close" not in script


def test_dry_run_summary_skips_drift_report_when_subject_did_not_match(
    tmp_path: Path,
) -> None:
    """The drift clause belongs inside the `match == true` arm, not after it."""
    fake_bin = stub_gh_issue_list(
        tmp_path,
        author=DISPATCH_DRIFT_AUTO_AUTHOR,
        other_calls="log",
        list_json=json.dumps(
            [
                {
                    "number": 101,
                    "body": DISPATCH_DRIFT_AUTO_MARKER,
                    "author": {"login": DISPATCH_DRIFT_AUTO_AUTHOR},
                },
                {
                    "number": 202,
                    "body": DISPATCH_DRIFT_AUTO_MARKER,
                    "author": {"login": DISPATCH_DRIFT_AUTO_AUTHOR},
                },
            ]
        ),
    )
    result = _run_dry_run_summary(fake_bin, match="false")
    assert result.returncode == 0, result.stderr
    assert "WOULD close" not in result.stdout
    assert NO_DRIFT_LINE not in result.stdout
    assert "no action would be taken" in result.stdout


TAG_CHECK_STEP_ID = "tag"
CREATE_TAG_STEP_NAME = "Create and push tag"
MATCH_TRUE_GATE = "steps.guard.outputs.match == 'true'"
TAG_NOT_EXISTS_GATE = "steps.tag.outputs.exists == 'false'"
MANUAL_DISPATCH_GATE = "github.event_name == 'workflow_dispatch'"


# --- Group F: `gh`-calling release steps (#1626) ---
#
# The existence guard and "Create GitHub Release" are the steps that touch a
# real release, and both read their inputs through inline `${{ }}` tokens, so
# they run through `_run_script`'s `expressions=` substitution with a
# recording `gh` shim first on `PATH`. Each test asserts the exact argv the
# shim saw -- the bug class here is a wrong flag or a wrong notes file -- and
# that the shim saw *something*: real `/usr/bin/gh` exists on dev hosts and
# runners, so a shim that lost `PATH` precedence must fail, not pass vacuously.

RELEASE_STEP_ID = "release"
CHANGELOG_STEP_ID = "changelog"
CREATE_RELEASE_STEP_NAME = "Create GitHub Release"
NOTES_FILE_NAME = "changelog-notes.txt"
RELEASE_VERSION = "1.24.1"
RELEASE_TAG = f"v{RELEASE_VERSION}"
VERSION_EXPRESSION = "${{ steps.guard.outputs.version }}"
NOTES_FOUND_EXPRESSION = "${{ steps.changelog.outputs.notes_found }}"
RELEASE_EXISTS_NOTICE = f"::notice::Release {RELEASE_TAG} already exists"
RELEASE_NOT_EXISTS_GATE = "steps.release.outputs.exists == 'false'"
NOT_DRY_RUN_GATE = "inputs.dry_run != true"


def _create_release_script() -> str:
    script: str = _steps()[_step_index_by_name(CREATE_RELEASE_STEP_NAME)]["run"]
    return script


def _run_release_guard(
    tmp_path: Path, *, view_exit: int
) -> tuple[subprocess.CompletedProcess[str], dict[str, str], Path]:
    fake_bin = stub_gh_recording(tmp_path, view_exit=view_exit)
    result, outputs = _run_step(
        RELEASE_STEP_ID,
        tmp_path,
        shim_env(fake_bin),
        expressions={VERSION_EXPRESSION: RELEASE_VERSION},
    )
    return result, outputs, fake_bin


def _repo_with_release_tag(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    *,
    annotated: bool,
    earlier_commit: bool,
) -> Path:
    """A checkout at the release commit whose `origin` already carries the tag.

    *annotated* makes the tag annotated rather than lightweight.
    *earlier_commit* puts it on the commit before HEAD, as a recovery cut of a
    different commit would leave it, instead of on HEAD.
    """
    repo = _repo_with_remote(
        make_git_repo,
        tmp_path,
        head_subject=f"chore(release): {RELEASE_TAG}",
        pyproject_version=RELEASE_VERSION,
        remote_tags=[],
    )
    target = "HEAD~1" if earlier_commit else "HEAD"
    annotate = ["-a", "-m", "release"] if annotated else []
    git_in(repo, "tag", *annotate, RELEASE_TAG, target)
    git_in(repo, "push", "origin", RELEASE_TAG)
    git_in(repo, "tag", "-d", RELEASE_TAG)
    return repo


def _run_create_release(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    *,
    notes_found: str,
    create_exit: int = 0,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    repo = _repo_with_release_tag(
        make_git_repo, tmp_path, annotated=False, earlier_commit=False
    )
    fake_bin = stub_gh_recording(tmp_path, create_exit=create_exit)
    runner_temp = _runner_temp(tmp_path, NOTES_TEXT)
    result, _outputs = _run_script(
        _create_release_script(),
        repo,
        shim_env(fake_bin, RUNNER_TEMP=str(runner_temp)),
        expressions={
            VERSION_EXPRESSION: RELEASE_VERSION,
            NOTES_FOUND_EXPRESSION: notes_found,
        },
    )
    return result, fake_bin, runner_temp


def test_release_guard_existing_release_outputs_exists_true(tmp_path: Path) -> None:
    result, outputs, fake_bin = _run_release_guard(tmp_path, view_exit=0)
    assert result.returncode == 0, result.stderr
    assert outputs["exists"] == "true"
    assert RELEASE_EXISTS_NOTICE in result.stdout
    assert_gh_calls(fake_bin, [["release", "view", RELEASE_TAG]])


def test_release_guard_absent_release_outputs_exists_false(tmp_path: Path) -> None:
    result, outputs, fake_bin = _run_release_guard(tmp_path, view_exit=1)
    assert result.returncode == 0, result.stderr
    assert outputs["exists"] == "false"
    assert RELEASE_EXISTS_NOTICE not in result.stdout
    assert_gh_calls(fake_bin, [["release", "view", RELEASE_TAG]])


def test_create_release_with_notes_passes_extracted_notes_file(
    make_git_repo: Callable[..., Path], tmp_path: Path
) -> None:
    result, fake_bin, runner_temp = _run_create_release(
        make_git_repo, tmp_path, notes_found="true"
    )
    assert result.returncode == 0, result.stderr
    assert_gh_calls(
        fake_bin,
        [
            [
                "release",
                "create",
                RELEASE_TAG,
                "--verify-tag",
                "--title",
                RELEASE_TAG,
                "--notes-file",
                f"{runner_temp}/{NOTES_FILE_NAME}",
            ]
        ],
    )
    assert "--generate-notes" not in gh_calls(fake_bin)[0]


def test_create_release_without_notes_generates_notes(
    make_git_repo: Callable[..., Path], tmp_path: Path
) -> None:
    """A notes file on disk must not leak into the `notes_found=false` branch."""
    result, fake_bin, _runner = _run_create_release(
        make_git_repo, tmp_path, notes_found="false"
    )
    assert result.returncode == 0, result.stderr
    assert_gh_calls(
        fake_bin,
        [
            [
                "release",
                "create",
                RELEASE_TAG,
                "--verify-tag",
                "--title",
                RELEASE_TAG,
                "--generate-notes",
            ]
        ],
    )
    assert "--notes-file" not in gh_calls(fake_bin)[0]


def test_create_release_failure_fails_the_step(
    make_git_repo: Callable[..., Path], tmp_path: Path
) -> None:
    """A failed `gh release create` must fail the job, not be swallowed."""
    result, fake_bin, _runner = _run_create_release(
        make_git_repo, tmp_path, notes_found="true", create_exit=1
    )
    assert result.returncode != 0
    assert gh_calls(fake_bin), "the gh shim recorded no calls -- is it on PATH?"


def test_create_release_has_no_tag_target_check_of_its_own() -> None:
    """The tag-target check has one definition, in the `tag-target` step."""
    script = _create_release_script()
    assert "ls-remote" not in script
    assert "rev-parse" not in script
    assert "--verify-tag" in script


def test_create_release_gated_on_absent_release_and_not_dry_run() -> None:
    step = _steps()[_step_index_by_name(CREATE_RELEASE_STEP_NAME)]
    assert RELEASE_NOT_EXISTS_GATE in step["if"]
    assert NOT_DRY_RUN_GATE in step["if"]


def test_release_guard_gated_on_match_true() -> None:
    assert _step(RELEASE_STEP_ID)["if"] == MATCH_TRUE_GATE


def test_create_release_reads_the_notes_file_the_extract_step_writes() -> None:
    """Ties `--notes-file` to the producer: a renamed file on either side
    would ship autogenerated-looking notes from a missing path."""
    notes_path = f'"$RUNNER_TEMP/{NOTES_FILE_NAME}"'
    assert notes_path in _script(CHANGELOG_STEP_ID)
    assert f"--notes-file {notes_path}" in _create_release_script()


# --- Group G: concurrency and job timeout (#3088) ---
#
# The actual v1.90.0 failure was the 15 min `timeout-minutes` killing the serial
# quality gate, not a later push superseding the run. Concurrency is hardened as
# defense in depth (per-commit key, explicit `cancel-in-progress: false`); the
# pins below stop either the timeout or the concurrency shape from regressing.

RELEASE_CONCURRENCY_GROUP = (
    "release-tag-${{ github.event.workflow_run.head_sha || github.sha }}"
)


def test_concurrency_group_is_keyed_on_the_commit_sha() -> None:
    assert _workflow()["concurrency"]["group"] == RELEASE_CONCURRENCY_GROUP


def test_concurrency_group_does_not_key_on_the_ref() -> None:
    """A ref-keyed group lets a later push to `main` queue behind, and replace,
    a pending release run for an earlier commit."""
    assert "github.ref" not in _workflow()["concurrency"]["group"]


def test_concurrency_cancel_in_progress_is_explicitly_false() -> None:
    """Explicit `False`, not an absent key or the string `"false"`: a release
    run must never be cancelled by a newer one."""
    assert _workflow()["concurrency"]["cancel-in-progress"] is False


# --- Group H: tag only a commit whose CI run succeeded (#4349) ---
#
# Release Tag runs when CI completes on `main` (`workflow_run`), so it runs no
# tests or gates. A fork PR whose branch is named `main` also matches the
# trigger's branch filter, so the job and step conditions are the security
# boundary; the pins below hold them exact.

CI_STATUS_STEP_ID = "ci-status"
CI_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci.yml"
CI_STATUS_STEP_NAME = "Require a successful CI run for this commit"
DECLINE_JOB = "release-not-tagged"
RUN_NAME_EXPRESSION = "${{ github.event.workflow_run.head_sha || github.sha }}"
TAG_JOB_IF = (
    f"{MANUAL_DISPATCH_GATE} || "
    "(github.event.workflow_run.conclusion == 'success' && "
    "github.event.workflow_run.event == 'push' && "
    "github.event.workflow_run.head_branch == 'main' && "
    "github.event.workflow_run.head_repository.full_name == github.repository)"
)
DECLINE_JOB_IF = (
    "github.event_name == 'workflow_run' && "
    "github.event.workflow_run.conclusion != 'success' && "
    "github.event.workflow_run.event == 'push' && "
    "github.event.workflow_run.head_branch == 'main' && "
    "github.event.workflow_run.head_repository.full_name == github.repository && "
    "startsWith(github.event.workflow_run.head_commit.message, 'chore(release):')"
)
FIXTURES_DIR = ROOT / "tests" / "fixtures"
SUCCESS_RUNS = (FIXTURES_DIR / "gh_api_ci_runs_success.json").read_text(
    encoding="utf-8"
)
CANCELLED_RUNS = (FIXTURES_DIR / "gh_api_ci_runs_cancelled.json").read_text(
    encoding="utf-8"
)
EMPTY_RUNS = (FIXTURES_DIR / "gh_api_ci_runs_empty.json").read_text(encoding="utf-8")
SUCCESS_RUN = (FIXTURES_DIR / "gh_api_ci_run_success.json").read_text(encoding="utf-8")
TRIGGERING_RUN_STEP_ID = "triggering-run"
EXPECTED_STATUS = "completed"
EXPECTED_CONCLUSION = "success"
# The values the runner supplies from the job-level `env:` block.
TAGGABLE_RUN_ENV = {
    "EXPECTED_STATUS": EXPECTED_STATUS,
    "EXPECTED_CONCLUSION": EXPECTED_CONCLUSION,
}


def test_triggers_are_completed_ci_runs_on_main_and_manual_dispatch() -> None:
    triggers = _on_block(_workflow())
    assert set(triggers) == {"workflow_run", "workflow_dispatch"}
    assert triggers["workflow_run"] == {
        "workflows": ["CI"],
        "types": ["completed"],
        "branches": ["main"],
    }
    assert triggers["workflow_dispatch"]["inputs"]["dry_run"]["default"] is True


def test_workflow_run_trigger_names_the_ci_workflow() -> None:
    ci_name = _load_workflow(CI_WORKFLOW_PATH)["name"]
    assert ci_name in _on_block(_workflow())["workflow_run"]["workflows"]


def test_tag_job_requires_a_successful_push_run_from_this_repo() -> None:
    assert _norm(_workflow()["jobs"][JOB]["if"]) == _norm(TAG_JOB_IF)


def test_checkout_takes_the_tested_commit() -> None:
    assert _steps()[0]["with"]["ref"] == RUN_NAME_EXPRESSION


def test_run_name_carries_the_tested_commit() -> None:
    assert _workflow()["run-name"] == f"Release Tag for {RUN_NAME_EXPRESSION}"


def test_release_tag_runs_no_tests_or_gates() -> None:
    for job in _workflow()["jobs"].values():
        assert "setup-uv" not in " ".join(step.get("uses", "") for step in job["steps"])
        for step in job["steps"]:
            run = step.get("run", "")
            for tool in ("pytest", "ruff", "mypy", "pre-commit", "uv "):
                assert tool not in run, f"{tool!r} in step {step.get('name')!r}"


def test_job_timeout_fits_a_gate_free_release() -> None:
    assert _workflow()["jobs"][JOB]["timeout-minutes"] == 10


def test_ci_status_step_precedes_tag_and_release_creation() -> None:
    ci_index = _step_index(CI_STATUS_STEP_ID)
    assert _step_index(TAG_CHECK_STEP_ID) < ci_index
    assert ci_index < _step_index_by_name(CREATE_TAG_STEP_NAME)
    assert ci_index < _step_index_by_name(CREATE_RELEASE_STEP_NAME)
    assert "continue-on-error" not in _step(CI_STATUS_STEP_ID)
    for step in _steps():
        condition = str(step.get("if", ""))
        for function in ("always()", "failure()", "!cancelled()"):
            assert function not in condition, step.get("name")


def test_ci_status_step_runs_only_for_dispatch_of_an_untagged_release() -> None:
    """The whole condition and the `DRY_RUN` mapping are pinned: a real dispatch
    must reach the check, and a dry-run dispatch only warns through it."""
    step = _step(CI_STATUS_STEP_ID)
    assert _norm(step["if"]) == _norm(
        f"{MATCH_TRUE_GATE} && {TAG_NOT_EXISTS_GATE} && {MANUAL_DISPATCH_GATE}"
    )
    assert step["env"] == {"DRY_RUN": "${{ inputs.dry_run }}"}


def test_job_defines_the_taggable_ci_run_once_for_both_lookups() -> None:
    """The manual and the automatic lookup read one job-level definition."""
    env = _workflow()["jobs"][JOB]["env"]
    assert env["EXPECTED_STATUS"] == EXPECTED_STATUS
    assert env["EXPECTED_CONCLUSION"] == EXPECTED_CONCLUSION
    for step_id in (CI_STATUS_STEP_ID, TRIGGERING_RUN_STEP_ID):
        assert "EXPECTED_STATUS" not in _step(step_id).get("env", {})
        assert "EXPECTED_CONCLUSION" not in _step(step_id).get("env", {})
        script = _script(step_id)
        assert "$EXPECTED_STATUS" in script
        assert "$EXPECTED_CONCLUSION" in script


def test_manual_lookup_does_not_hardcode_the_success_conclusion() -> None:
    assert '"success"' not in _script(CI_STATUS_STEP_ID)
    assert '"completed"' not in _script(CI_STATUS_STEP_ID)


def test_decline_job_reports_only_unsuccessful_release_commit_runs() -> None:
    job = _workflow()["jobs"][DECLINE_JOB]
    assert _norm(job["if"]) == _norm(DECLINE_JOB_IF)
    assert job["permissions"] == {}


def test_decline_job_fails_loudly_with_the_rerun_command(tmp_path: Path) -> None:
    run_script: str = _workflow()["jobs"][DECLINE_JOB]["steps"][0]["run"]
    assert "${{" not in run_script
    summary = tmp_path / "summary.md"
    result, _outputs = _run_script(
        run_script,
        tmp_path,
        extra_env={
            "CONCLUSION": "cancelled",
            "HEAD_SHA": "abc123",
            "RUN_ID": "4242",
            "RUN_URL": "https://example.invalid/run/4242",
            "GITHUB_STEP_SUMMARY": str(summary),
        },
    )
    assert result.returncode == 1
    [annotation] = [
        line for line in result.stdout.splitlines() if line.startswith(ERROR_PREFIX)
    ]
    text = summary.read_text(encoding="utf-8")
    for needle in (
        "cancelled",
        "abc123",
        "gh run rerun 4242",
        "https://example.invalid/run/4242",
    ):
        assert needle in annotation
        assert needle in text


def _untagged_release_repo(
    make_git_repo: Callable[..., Path], tmp_path: Path
) -> tuple[Path, str]:
    """A repo whose HEAD is an untagged release commit, plus that commit's SHA."""
    repo = _repo_with_remote(
        make_git_repo,
        tmp_path,
        head_subject="chore(release): v1.33.0",
        pyproject_version="1.33.0",
        remote_tags=[],
    )
    return repo, git_in(repo, "rev-parse", "HEAD")


def _run_ci_status(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    *,
    response: str,
    dry_run: str,
    exit_code: int = 0,
) -> tuple[subprocess.CompletedProcess[str], dict[str, str], Path, str, Path]:
    repo, head = _untagged_release_repo(make_git_repo, tmp_path)
    fake_bin = stub_gh_api(tmp_path, response=response, exit_code=exit_code)
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")
    result, outputs = _run_step(
        CI_STATUS_STEP_ID,
        repo,
        shim_env(
            fake_bin,
            **TAGGABLE_RUN_ENV,
            DRY_RUN=dry_run,
            GITHUB_REPOSITORY="owner/repo",
            GITHUB_STEP_SUMMARY=str(summary),
        ),
    )
    return result, outputs, fake_bin, head, summary


def test_ci_status_green_run_passes(
    make_git_repo: Callable[..., Path], tmp_path: Path
) -> None:
    result, outputs, fake_bin, head, _ = _run_ci_status(
        make_git_repo, tmp_path, response=SUCCESS_RUNS, dry_run="false"
    )
    assert result.returncode == 0, result.stderr
    assert outputs["green"] == "true"
    [call] = gh_calls(fake_bin)
    parts = urlsplit(call[1])
    assert parts.path == "repos/owner/repo/actions/workflows/ci.yml/runs"
    assert parse_qs(parts.query, keep_blank_values=True) == {
        "head_sha": [head],
        "event": ["push"],
        "branch": ["main"],
    }


def _unfinished_success_runs() -> str:
    """The captured green run, altered so its status is not the expected one."""
    captured: dict[str, Any] = json.loads(SUCCESS_RUNS)
    for run in captured["workflow_runs"]:
        run["status"] = "in_progress"
    return json.dumps(captured)


@pytest.mark.parametrize(
    "response",
    [CANCELLED_RUNS, EMPTY_RUNS, _unfinished_success_runs()],
    ids=["cancelled", "empty", "unfinished"],
)
def test_ci_status_without_success_fails_a_real_dispatch(
    make_git_repo: Callable[..., Path], tmp_path: Path, response: str
) -> None:
    result, outputs, _, head, summary = _run_ci_status(
        make_git_repo, tmp_path, response=response, dry_run="false"
    )
    assert result.returncode == 1
    assert ERROR_PREFIX in result.stdout
    assert outputs["green"] == "false"
    assert head in summary.read_text(encoding="utf-8")


def test_ci_status_without_success_only_warns_in_dry_run(
    make_git_repo: Callable[..., Path], tmp_path: Path
) -> None:
    result, outputs, _, _, _ = _run_ci_status(
        make_git_repo, tmp_path, response=CANCELLED_RUNS, dry_run="true"
    )
    assert result.returncode == 0, result.stderr
    assert outputs["green"] == "false"
    assert WARNING_PREFIX in result.stdout


def test_ci_status_api_failure_fails_the_step(
    make_git_repo: Callable[..., Path], tmp_path: Path
) -> None:
    result, outputs, _, _, _ = _run_ci_status(
        make_git_repo, tmp_path, response="", dry_run="false", exit_code=4
    )
    assert result.returncode != 0
    assert outputs.get("green") != "true"


def test_triggering_run_step_guards_automatic_runs_before_tag_and_release() -> None:
    step = _step(TRIGGERING_RUN_STEP_ID)
    assert _norm(step["if"]) == (
        f"{MATCH_TRUE_GATE} && {TAG_NOT_EXISTS_GATE} && "
        "github.event_name == 'workflow_run'"
    )
    # The taggable-run definition lives in the job env, not here.
    assert step["env"] == {"RUN_ID": "${{ github.event.workflow_run.id }}"}
    assert "${{" not in step["run"]
    assert "continue-on-error" not in step
    index = _step_index(TRIGGERING_RUN_STEP_ID)
    assert _step_index(TAG_CHECK_STEP_ID) < index
    assert index < _step_index_by_name(CREATE_TAG_STEP_NAME)
    assert index < _step_index_by_name(CREATE_RELEASE_STEP_NAME)


def _run_triggering_run_check(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    *,
    overrides: dict[str, Any],
    exit_code: int = 0,
) -> tuple[subprocess.CompletedProcess[str], Path, str]:
    """Run the step against the captured run, with *overrides* applied to it.

    The captured `head_sha` is swapped for the test repo's HEAD first, so an
    empty *overrides* is the green case.
    """
    repo, head = _untagged_release_repo(make_git_repo, tmp_path)
    captured: dict[str, Any] = json.loads(SUCCESS_RUN)
    fake_bin = stub_gh_api(
        tmp_path,
        response=json.dumps({**captured, "head_sha": head, **overrides}),
        exit_code=exit_code,
    )
    result, _outputs = _run_step(
        TRIGGERING_RUN_STEP_ID,
        repo,
        shim_env(
            fake_bin,
            **TAGGABLE_RUN_ENV,
            RUN_ID="4242",
            GITHUB_REPOSITORY="owner/repo",
            GITHUB_STEP_SUMMARY=str(tmp_path / "summary.md"),
        ),
    )
    return result, fake_bin, head


def test_triggering_run_still_successful_passes(
    make_git_repo: Callable[..., Path], tmp_path: Path
) -> None:
    result, fake_bin, _head = _run_triggering_run_check(
        make_git_repo, tmp_path, overrides={}
    )
    assert result.returncode == 0, result.stderr
    assert ERROR_PREFIX not in result.stdout
    [call] = gh_calls(fake_bin)
    assert call[:2] == ["api", "repos/owner/repo/actions/runs/4242"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"run_attempt": 2, "conclusion": "failure"},
        {"run_attempt": 2, "conclusion": "cancelled"},
        {"run_attempt": 2, "status": "in_progress", "conclusion": None},
        {"head_sha": "0" * 40},
    ],
    ids=["failed", "cancelled", "unfinished", "other-commit"],
)
def test_triggering_run_no_longer_successful_fails_the_job(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    overrides: dict[str, Any],
) -> None:
    result, _fake_bin, head = _run_triggering_run_check(
        make_git_repo, tmp_path, overrides=overrides
    )
    assert result.returncode == 1
    [annotation] = [
        line for line in result.stdout.splitlines() if line.startswith(ERROR_PREFIX)
    ]
    assert head in annotation
    assert "gh run rerun 4242" in annotation
    assert head in (tmp_path / "summary.md").read_text(encoding="utf-8")


def test_triggering_run_lookup_failure_fails_the_job(
    make_git_repo: Callable[..., Path], tmp_path: Path
) -> None:
    result, fake_bin, _head = _run_triggering_run_check(
        make_git_repo, tmp_path, overrides={}, exit_code=4
    )
    assert result.returncode == 4
    assert gh_calls(fake_bin)


def test_dry_run_summary_would_not_tag_when_ci_is_not_green(tmp_path: Path) -> None:
    fake_bin = stub_gh_issue_list(
        tmp_path,
        author=DISPATCH_DRIFT_AUTO_AUTHOR,
        other_calls="log",
        list_json=json.dumps(
            [
                {
                    "number": 101,
                    "body": DISPATCH_DRIFT_AUTO_MARKER,
                    "author": {"login": DISPATCH_DRIFT_AUTO_AUTHOR},
                }
            ]
        ),
    )
    result = _run_dry_run_summary(
        fake_bin, tag_exists="false", release_exists="false", ci_green="false"
    )
    assert result.returncode == 0, result.stderr
    assert "WOULD create" not in result.stdout
    assert "CI has not succeeded for this commit" in result.stdout
    assert "would NOT create a release" in result.stdout
    assert "WOULD close" not in result.stdout
    assert "would NOT close dispatch-drift issues" in result.stdout


def test_dry_run_summary_would_tag_when_ci_check_was_skipped(tmp_path: Path) -> None:
    fake_bin = stub_gh_issue_list(tmp_path, list_json="[]")
    result = _run_dry_run_summary(
        fake_bin, tag_exists="false", release_exists="false", ci_green=""
    )
    assert result.returncode == 0, result.stderr
    assert "WOULD create and push tag v1.33.0" in result.stdout


# --- Group I: the existing tag must point at this commit (#4349) ---
#
# `--verify-tag` checks only that the tag exists, so the `tag-target` step refuses
# a tag on another commit. It runs in a dry run too, where it reports instead of
# failing, so the dry-run summary cannot promise what the real run would refuse.

TAG_TARGET_STEP_ID = "tag-target"
TAG_TARGET_STEP_NAME = "Verify the existing tag points at this commit"
TAG_TARGET_IF = (
    f"{MATCH_TRUE_GATE} && steps.tag.outputs.exists == 'true' && "
    f"{RELEASE_NOT_EXISTS_GATE}"
)
MISMATCH_TEXT = "points to"
AT_HEAD_TAGS = [
    pytest.param(False, id="lightweight"),
    pytest.param(True, id="annotated"),
]
EARLIER_COMMIT_TAGS = [
    pytest.param(False, id="lightweight-earlier-commit"),
    pytest.param(True, id="annotated-earlier-commit"),
]


def _run_tag_target(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    *,
    annotated: bool,
    earlier_commit: bool,
    dry_run: str,
    break_origin: bool = False,
) -> tuple[subprocess.CompletedProcess[str], dict[str, str], Path, Path]:
    """Run `tag-target` with the runner's flags (`bash -e`, no `pipefail`).

    Returns the result, the step outputs, the recording `gh` shim dir and the
    step summary file.
    """
    repo = _repo_with_release_tag(
        make_git_repo, tmp_path, annotated=annotated, earlier_commit=earlier_commit
    )
    if break_origin:
        git_in(repo, "remote", "set-url", "origin", str(tmp_path / "no-such-origin"))
    fake_bin = stub_gh_recording(tmp_path)
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")
    result, outputs = _run_step(
        TAG_TARGET_STEP_ID,
        repo,
        shim_env(
            fake_bin,
            VERSION=RELEASE_VERSION,
            DRY_RUN=dry_run,
            GITHUB_STEP_SUMMARY=str(summary),
        ),
        shell_flags=_declared_shell_flags(TAG_TARGET_STEP_ID),
    )
    return result, outputs, fake_bin, summary


def test_tag_target_step_runs_for_an_existing_tag_and_a_missing_release() -> None:
    step = _step(TAG_TARGET_STEP_ID)
    assert step["name"] == TAG_TARGET_STEP_NAME
    assert _norm(step["if"]) == _norm(TAG_TARGET_IF)
    assert step["env"] == {
        "VERSION": "${{ steps.guard.outputs.version }}",
        "DRY_RUN": "${{ inputs.dry_run }}",
    }
    assert "${{" not in step["run"]
    assert "continue-on-error" not in step
    assert "shell" not in step, "the no-pipefail default is what the step must survive"


def test_tag_target_step_sits_between_the_release_lookups_and_release_creation() -> (
    None
):
    index = _step_index(TAG_TARGET_STEP_ID)
    assert _step_index(RELEASE_STEP_ID) < index
    assert _step_index(CHANGELOG_STEP_ID) < index
    assert index < _step_index_by_name(CREATE_RELEASE_STEP_NAME)


def test_tag_target_step_is_read_only() -> None:
    script = _script(TAG_TARGET_STEP_ID)
    for write in ("git tag", "git push", "gh release", "gh issue"):
        assert write not in script


@pytest.mark.parametrize("annotated", AT_HEAD_TAGS)
@pytest.mark.parametrize("dry_run", ["true", "false", ""])
def test_tag_target_accepts_a_tag_that_points_at_head(
    make_git_repo: Callable[..., Path], tmp_path: Path, annotated: bool, dry_run: str
) -> None:
    """An annotated tag's own object id is not HEAD; its peeled commit is."""
    result, outputs, _fake_bin, _summary = _run_tag_target(
        make_git_repo,
        tmp_path,
        annotated=annotated,
        earlier_commit=False,
        dry_run=dry_run,
    )
    assert result.returncode == 0, result.stderr
    assert outputs["ok"] == "true"
    assert WARNING_PREFIX not in result.stdout
    assert ERROR_PREFIX not in result.stdout


@pytest.mark.parametrize("annotated", EARLIER_COMMIT_TAGS)
def test_tag_target_fails_a_real_run_on_a_tag_at_another_commit(
    make_git_repo: Callable[..., Path], tmp_path: Path, annotated: bool
) -> None:
    result, outputs, fake_bin, summary = _run_tag_target(
        make_git_repo,
        tmp_path,
        annotated=annotated,
        earlier_commit=True,
        dry_run="false",
    )
    assert result.returncode == 1
    assert outputs["ok"] == "false"
    assert gh_calls(fake_bin) == []
    head = git_in(tmp_path / "workspace", "rev-parse", "HEAD")
    [annotation] = [
        line for line in result.stdout.splitlines() if line.startswith(ERROR_PREFIX)
    ]
    assert RELEASE_TAG in annotation
    assert head in annotation
    assert head in summary.read_text(encoding="utf-8")


@pytest.mark.parametrize("annotated", EARLIER_COMMIT_TAGS)
def test_dry_run_reports_a_tag_at_another_commit_without_failing_or_promising(
    make_git_repo: Callable[..., Path], tmp_path: Path, annotated: bool
) -> None:
    """A dry run must not fail for what a real run fails on, and must not
    preview a release or a drift closure that the real run would never reach."""
    result, outputs, _fake_bin, summary = _run_tag_target(
        make_git_repo,
        tmp_path,
        annotated=annotated,
        earlier_commit=True,
        dry_run="true",
    )
    assert result.returncode == 0, result.stderr
    assert outputs["ok"] == "false"
    [annotation] = [
        line for line in result.stdout.splitlines() if line.startswith(WARNING_PREFIX)
    ]
    head = git_in(tmp_path / "workspace", "rev-parse", "HEAD")
    assert RELEASE_TAG in annotation
    assert head in annotation
    assert ERROR_PREFIX not in result.stdout
    assert head in summary.read_text(encoding="utf-8")

    drift_bin = stub_gh_issue_list(
        tmp_path,
        author=DISPATCH_DRIFT_AUTO_AUTHOR,
        other_calls="log",
        list_json=json.dumps(
            [
                {
                    "number": 101,
                    "body": DISPATCH_DRIFT_AUTO_MARKER,
                    "author": {"login": DISPATCH_DRIFT_AUTO_AUTHOR},
                }
            ]
        ),
    )
    preview = _run_dry_run_summary(
        drift_bin,
        tag_exists="true",
        release_exists="false",
        tag_target_ok=outputs["ok"],
    )
    assert preview.returncode == 0, preview.stderr
    assert "WOULD create" not in preview.stdout
    assert "WOULD close" not in preview.stdout
    assert "points at another commit — would NOT create a release" in preview.stdout
    assert "would NOT close dispatch-drift issues" in preview.stdout


def test_dry_run_summary_previews_release_and_closure_when_the_tag_target_is_ok(
    tmp_path: Path,
) -> None:
    fake_bin = stub_gh_issue_list(tmp_path, list_json="[]")
    result = _run_dry_run_summary(
        fake_bin, tag_exists="true", release_exists="false", tag_target_ok="true"
    )
    assert result.returncode == 0, result.stderr
    assert "WOULD create release v1.33.0" in result.stdout
    assert NO_DRIFT_LINE in result.stdout


def test_tag_target_remote_lookup_failure_fails_the_step_not_the_comparison(
    make_git_repo: Callable[..., Path], tmp_path: Path
) -> None:
    """Without `pipefail` a failed `git ls-remote` piped into awk would leave an
    empty tag commit and be reported as a tag on another commit."""
    result, outputs, _fake_bin, _summary = _run_tag_target(
        make_git_repo,
        tmp_path,
        annotated=False,
        earlier_commit=False,
        dry_run="false",
        break_origin=True,
    )
    assert result.returncode != 0
    assert "ok" not in outputs
    assert MISMATCH_TEXT not in result.stdout + result.stderr
    assert "no-such-origin" in result.stderr


# --- Group J: recovery text (#4349) ---

PLAYBOOK_PATH = ROOT / "docs" / "release-playbook.md"
DISPATCH_GUARD_PATH = ROOT / ".github" / "workflows" / "dispatch-guard.yml"


TOP_RELATIVE_PREFIX = ":/"
RECOVERY_FETCH = "git fetch origin +refs/heads/main:refs/remotes/origin/main tag v"


def _guarded_pathspec_list() -> list[str]:
    """Repository-root-relative pathspecs from `dispatch-guard.yml`'s `push.paths`.

    A bare `src/cw/...` pathspec is relative to the cwd, so run from a
    subdirectory it matches nothing and an empty `git log` reads as "safe".
    """
    paths = _on_block(_load_workflow(DISPATCH_GUARD_PATH))["push"]["paths"]
    return [f"{TOP_RELATIVE_PREFIX}{path.removesuffix('**')}" for path in paths]


def _guarded_pathspecs() -> str:
    return " ".join(_guarded_pathspec_list())


def test_guarded_pathspecs_are_all_repository_root_relative() -> None:
    specs = _guarded_pathspec_list()
    assert specs
    assert all(spec.startswith(TOP_RELATIVE_PREFIX) for spec in specs), specs
    assert not any(spec.startswith(f"{TOP_RELATIVE_PREFIX}/") for spec in specs)


def _playbook() -> str:
    return " ".join(PLAYBOOK_PATH.read_text(encoding="utf-8").split())


def test_closer_failure_warning_says_to_check_for_later_guarded_changes() -> None:
    step = next(s for s in _steps() if s.get("name") == WARN_STEP_NAME)
    text = " ".join(step["run"].split())
    assert (
        "git log --oneline v${{ steps.guard.outputs.version }}..origin/main -- "
        f"{_guarded_pathspecs()}"
    ) in text
    assert f"{RECOVERY_FETCH}${{{{ steps.guard.outputs.version }}}}" in text
    assert (
        "If the fetch fails, or git log fails, or git log prints anything, "
        "stop and leave the issues open"
    ) in text


def test_playbook_tells_the_operator_to_check_guarded_paths_before_closing() -> None:
    text = _playbook()
    assert (
        f"git log --oneline v<version>..origin/main -- {_guarded_pathspecs()}" in text
    )
    assert f"`{RECOVERY_FETCH}<version>`" in text
    assert (
        "If the fetch fails, or `git log` fails, or `git log` prints anything, "
        "stop and leave the issue open"
    ) in text


def test_playbook_rerun_lookup_keeps_only_automatic_release_runs() -> None:
    text = _playbook()
    assert "--json databaseId,displayTitle,conclusion,event" in text
    assert 'select(.event == "workflow_run" and (.displayTitle | endswith(' in text
    assert f"the failed or cancelled job is `{JOB}`" in text
    assert f"`{DECLINE_JOB}`" in text
