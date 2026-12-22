"""Guard tests for `.github/workflows/ci-stall-retry.yml` (#4496).

A macOS job that no hosted runner ever acquires ends `cancelled` with no runner
and no steps, and the run concludes `failure`. The workflow re-runs that one
job, once. These tests execute the step's literal `run:` block against a routed
`gh` fake that applies the step's own `--jq` filters.

The job and run records are captured `gh api` responses
(`tests/fixtures/gh_api_ci_stall_*.json`; only personal values are redacted in
the run record). Each case derives from a captured record by overriding only the
fields it names.
"""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests._shared.git_repos import _clean_git_env
from tests._shared.workflow_text import _load_workflow, _on_block
from tests._tool_fakes import gh_calls, shim_env, stub_gh_api_routes

ROOT = Path(__file__).parent.parent
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci-stall-retry.yml"
CI_PATH = ROOT / ".github" / "workflows" / "ci.yml"
README_PATH = ROOT / ".github" / "workflows" / "README.md"
FIXTURES = ROOT / "tests" / "fixtures"

JOB_ID = "retry-macos-stall"
STEP_ID = "retry"
MACOS_JOB = "test (macos-latest, 3.13)"
UBUNTU_JOB = "test (ubuntu-latest, 3.13)"

JOBS_ROUTE = "/attempts/1/jobs"
RUNS_ROUTE = "/workflows/ci.yml/runs"
RERUN_ROUTE = "/rerun"


def _fixture(name: str) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return payload


def _job(name: str, **overrides: object) -> dict[str, Any]:
    """The captured job called *name*, with only *overrides* changed."""
    jobs = _fixture("gh_api_ci_stall_jobs.json")["jobs"]
    record = next(job for job in jobs if job["name"] == name)
    return {**copy.deepcopy(record), **overrides}


def _run_record(**overrides: object) -> dict[str, Any]:
    """The captured workflow-run record, with only *overrides* changed."""
    record = _fixture("gh_api_ci_stall_runs.json")["workflow_runs"][0]
    return {**copy.deepcopy(record), **overrides}


STALL = _job(MACOS_JOB)
UBUNTU_OK = _job(UBUNTU_JOB)
RUNNER = UBUNTU_OK["runner_name"]
STEPS = UBUNTU_OK["steps"]
CURRENT = _run_record()
REPO = CURRENT["repository"]["full_name"]
HEAD_REPO = CURRENT["head_repository"]["full_name"]
HEAD_BRANCH = CURRENT["head_branch"]
RUN_ID = CURRENT["id"]
RUN_NUMBER = CURRENT["run_number"]


def _workflow_job() -> dict[str, Any]:
    job: dict[str, Any] = _load_workflow(WORKFLOW_PATH)["jobs"][JOB_ID]
    return job


def _step() -> dict[str, Any]:
    step: dict[str, Any] = next(
        s for s in _workflow_job()["steps"] if s.get("id") == STEP_ID
    )
    return step


def _run_retry(
    tmp_path: Path,
    jobs: list[dict[str, Any]],
    runs: list[dict[str, Any]] | None = None,
    *,
    exits: dict[str, int] | None = None,
    without: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[list[str]], Path]:
    """Run the step's literal script; return result, `gh` argvs and summary file."""
    exits = exits or {}
    payloads = {
        JOBS_ROUTE: {"total_count": len(jobs), "jobs": jobs},
        RUNS_ROUTE: {
            "total_count": len(runs or []),
            "workflow_runs": [CURRENT] if runs is None else runs,
        },
        RERUN_ROUTE: {},
    }
    fake_bin = stub_gh_api_routes(
        tmp_path,
        {
            route: (exits.get(route, 0), json.dumps(payload))
            for route, payload in payloads.items()
        },
    )
    summary = tmp_path / "summary.md"
    env = {
        **_clean_git_env(),
        **shim_env(fake_bin),
        "GH_TOKEN": "fake-token",
        "REPO": REPO,
        "RUN_ID": str(RUN_ID),
        "RUN_NUMBER": str(RUN_NUMBER),
        "HEAD_BRANCH": HEAD_BRANCH,
        "HEAD_REPO": HEAD_REPO,
        "JOB_NAME": _step()["env"]["JOB_NAME"],
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    if without is not None:
        del env[without]
    result = subprocess.run(
        ["/bin/bash", "-eo", "pipefail", "-c", _step()["run"]],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return result, gh_calls(fake_bin), summary


def _posts(calls: list[list[str]]) -> list[list[str]]:
    return [call for call in calls if "POST" in call]


def _rerun_call(job: dict[str, Any]) -> list[str]:
    return ["api", "-X", "POST", f"repos/{REPO}/actions/jobs/{job['id']}/rerun"]


# --- Shape ---


def test_triggers_on_completed_ci_runs() -> None:
    ci_name = _load_workflow(CI_PATH)["name"]
    assert _on_block(_load_workflow(WORKFLOW_PATH)) == {
        "workflow_run": {"workflows": [ci_name], "types": ["completed"]}
    }


def test_job_runs_only_for_a_first_failed_pull_request_attempt() -> None:
    assert " ".join(_workflow_job()["if"].split()) == (
        "github.event.workflow_run.event == 'pull_request' && "
        "github.event.workflow_run.conclusion == 'failure' && "
        "github.event.workflow_run.run_attempt == 1"
    )


def test_only_the_job_holds_a_token_scope() -> None:
    assert _load_workflow(WORKFLOW_PATH)["permissions"] == {}
    assert _workflow_job()["permissions"] == {"actions": "write"}


def test_no_step_checks_out_or_uses_third_party_code() -> None:
    assert [s for s in _workflow_job()["steps"] if "uses" in s] == []


def test_step_env_carries_every_run_value() -> None:
    assert _step()["shell"] == "bash"
    assert _step()["env"] == {
        "GH_TOKEN": "${{ secrets.GITHUB_TOKEN }}",
        "REPO": "${{ github.repository }}",
        "RUN_ID": "${{ github.event.workflow_run.id }}",
        "RUN_NUMBER": "${{ github.event.workflow_run.run_number }}",
        "HEAD_BRANCH": "${{ github.event.workflow_run.head_branch }}",
        "HEAD_REPO": "${{ github.event.workflow_run.head_repository.full_name }}",
        "JOB_NAME": _load_workflow(CI_PATH)["jobs"]["test-macos"]["name"],
    }


def test_readme_documents_the_workflow() -> None:
    rows = [
        line
        for line in README_PATH.read_text(encoding="utf-8").splitlines()
        if line.startswith("|") and "`ci-stall-retry.yml`" in line
    ]
    assert len(rows) == 1, rows


# --- Classification ---


@pytest.mark.parametrize(
    "jobs",
    [
        pytest.param([STALL], id="observed-stall"),
        pytest.param([_job(MACOS_JOB, runner_name=None)], id="runner-name-null"),
        pytest.param(
            [_job(UBUNTU_JOB, conclusion="failure"), STALL],
            id="ubuntu-failure-plus-stall",
        ),
    ],
)
def test_runner_stall_reruns_only_the_macos_job(
    tmp_path: Path, jobs: list[dict[str, Any]]
) -> None:
    result, calls, summary = _run_retry(tmp_path, jobs)

    assert result.returncode == 0, result.stderr
    assert calls[0][:2] == [
        "api",
        f"repos/{REPO}/actions/runs/{RUN_ID}/attempts/1/jobs?per_page=100",
    ]
    assert _posts(calls) == [_rerun_call(STALL)]
    line = f"Re-ran stalled job {STALL['id']} of run {RUN_ID}."
    assert line in result.stdout
    assert summary.read_text(encoding="utf-8") == f"{line}\n"


@pytest.mark.parametrize(
    "jobs",
    [
        pytest.param(
            [_job(MACOS_JOB, conclusion="failure", runner_name=RUNNER, steps=STEPS)],
            id="real-failure",
        ),
        pytest.param(
            [_job(MACOS_JOB, runner_name=RUNNER, steps=STEPS)], id="cancelled-mid-run"
        ),
        pytest.param([_job(MACOS_JOB, steps=STEPS)], id="no-runner-has-steps"),
        pytest.param([_job(MACOS_JOB, runner_name=RUNNER)], id="runner-no-steps"),
        pytest.param([_job(MACOS_JOB, conclusion="success")], id="success"),
        pytest.param([_job(MACOS_JOB, conclusion="skipped")], id="skipped"),
        pytest.param(
            [
                _job(UBUNTU_JOB, conclusion="cancelled", runner_name="", steps=[]),
                _job(MACOS_JOB, conclusion="success"),
            ],
            id="only-ubuntu-has-the-stall-shape",
        ),
    ],
)
def test_anything_else_is_not_retried(
    tmp_path: Path, jobs: list[dict[str, Any]]
) -> None:
    result, calls, _ = _run_retry(tmp_path, jobs)

    assert result.returncode == 0, result.stderr
    assert "No runner stall" in result.stdout
    assert len(calls) == 1, calls


# --- Supersede check ---


def test_newer_run_of_the_same_head_suppresses_the_retry(tmp_path: Path) -> None:
    newer = _run_record(run_number=RUN_NUMBER + 1)

    result, calls, _ = _run_retry(tmp_path, [STALL], [newer, CURRENT])

    assert result.returncode == 0, result.stderr
    assert "superseded" in result.stdout
    assert _posts(calls) == []


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(
            _run_record(
                run_number=RUN_NUMBER + 1,
                head_repository={
                    **CURRENT["head_repository"],
                    "full_name": "someone/fork",
                },
            ),
            id="newer-run-from-another-repo",
        ),
        pytest.param(CURRENT, id="same-run-number"),
        pytest.param(_run_record(run_number=RUN_NUMBER - 1), id="lower-run-number"),
    ],
)
def test_unrelated_runs_do_not_suppress_the_retry(
    tmp_path: Path, other: dict[str, Any]
) -> None:
    result, calls, _ = _run_retry(tmp_path, [STALL], [other])

    assert result.returncode == 0, result.stderr
    assert _posts(calls) == [_rerun_call(STALL)]


def test_newer_run_query_is_a_filtered_get(tmp_path: Path) -> None:
    _, calls, _ = _run_retry(tmp_path, [STALL])

    query = calls[1]
    assert query[:4] == ["api", "-X", "GET", f"repos/{REPO}/actions{RUNS_ROUTE}"]
    pairs = [query[i + 1] for i, arg in enumerate(query) if arg == "-f"]
    assert pairs == [f"branch={HEAD_BRANCH}", "event=pull_request", "per_page=100"]


# --- Errors ---


@pytest.mark.parametrize("route", [JOBS_ROUTE, RUNS_ROUTE])
def test_failed_read_fails_the_step_without_a_post(tmp_path: Path, route: str) -> None:
    result, calls, _ = _run_retry(tmp_path, [STALL], exits={route: 1})

    assert result.returncode != 0
    assert _posts(calls) == []


def test_failed_rerun_names_the_manual_command(tmp_path: Path) -> None:
    result, _, summary = _run_retry(tmp_path, [STALL], exits={RERUN_ROUTE: 1})

    assert result.returncode == 1
    assert "::error::" in result.stdout
    assert f"gh run rerun --job {STALL['id']}" in result.stdout
    assert not summary.exists()


def test_missing_step_env_fails_before_any_post(tmp_path: Path) -> None:
    result, calls, _ = _run_retry(tmp_path, [STALL], without="HEAD_BRANCH")

    assert result.returncode != 0
    assert "HEAD_BRANCH" in result.stderr
    assert _posts(calls) == []


def test_runs_outside_actions_without_a_step_summary(tmp_path: Path) -> None:
    result, calls, _ = _run_retry(tmp_path, [STALL], without="GITHUB_STEP_SUMMARY")

    assert result.returncode == 0, result.stderr
    assert _posts(calls) == [_rerun_call(STALL)]
