"""Guard tests for `.github/workflows/macos-weekly-report.yml` (#4553).

A macOS job that no hosted runner ever acquires ends `cancelled` with no runner
and no steps, and the run concludes `failure` (#4496). The workflow re-runs that
job up to a bound of run attempts (#4521), then files a stall issue. Any other
job that did not pass gets a failure issue. An open issue of the same kind gets a
comment instead of a duplicate. These tests execute the step's literal `run:`
block against a routed `gh` fake that applies the step's own `--jq` filters.

The job and issue records are captured `gh api` responses
(`tests/fixtures/gh_api_ci_stall_jobs*.json`, `gh_api_macos_weekly_issues.json`).
Each case derives from a captured record by overriding only the fields it names.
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
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
WORKFLOW_PATH = WORKFLOWS_DIR / "macos-weekly-report.yml"
WEEKLY_PATH = WORKFLOWS_DIR / "macos-weekly.yml"
README_PATH = WORKFLOWS_DIR / "README.md"
FIXTURES = ROOT / "tests" / "fixtures"

JOB_ID = "report"
STEP_ID = "report"
MACOS_JOB = "test (macos-latest, 3.13)"
UBUNTU_JOB = "test (ubuntu-latest, 3.13)"

BOT = "github-actions[bot]"
MAX_ATTEMPTS = 5
FAILURE_MARKER = "<!-- macos-weekly-failure -->"
STALL_MARKER = "<!-- macos-weekly-stall -->"
FAILURE_TITLE = "ci(macos): weekly macOS test failed"
STALL_TITLE = "ci(macos): weekly macOS test got no runner (stall, not a test failure)"


def _fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _job(name: str, **overrides: object) -> dict[str, Any]:
    """The captured job called *name*, with only *overrides* changed."""
    jobs = _fixture("gh_api_ci_stall_jobs.json")["jobs"]
    record = next(job for job in jobs if job["name"] == name)
    return {**copy.deepcopy(record), **overrides}


def _issue(number: int, body: str | None, **overrides: object) -> dict[str, Any]:
    """The captured bot issue, reopened, with only the named fields changed."""
    record = copy.deepcopy(_fixture("gh_api_macos_weekly_issues.json")[0])
    return {**record, "number": number, "state": "open", "body": body, **overrides}


STALL = _job(MACOS_JOB)
PASSED = _job(UBUNTU_JOB) | {"name": MACOS_JOB}
RUNNER = PASSED["runner_name"]
STEPS = PASSED["steps"]
FAILED = _job(MACOS_JOB, conclusion="failure", runner_name=RUNNER, steps=STEPS)
ATTEMPT_2_JOBS = _fixture("gh_api_ci_stall_jobs_attempt2.json")["jobs"]
RUN_ID = STALL["run_id"]
REPO = STALL["run_url"].split("/repos/")[1].split("/actions/")[0]

CREATE_ROUTE = f"-X POST repos/{REPO}/issues -f"
COMMENT_ROUTE = f"-X POST repos/{REPO}/issues/"
LIST_ROUTE = f"-X GET repos/{REPO}/issues -f"
RERUN_ROUTE = "/rerun"

FAILURE_ISSUE = _issue(71, f"did not pass {FAILURE_MARKER}")
STALL_ISSUE = _issue(72, f"got no runner {STALL_MARKER}")


def _jobs_route(attempt: int) -> str:
    return f"/attempts/{attempt}/jobs"


def _run_url(attempt: int) -> str:
    return f"https://github.com/{REPO}/actions/runs/{RUN_ID}/attempts/{attempt}"


def _workflow_job() -> dict[str, Any]:
    job: dict[str, Any] = _load_workflow(WORKFLOW_PATH)["jobs"][JOB_ID]
    return job


def _step() -> dict[str, Any]:
    [step] = _workflow_job()["steps"]
    assert step["id"] == STEP_ID
    return dict(step)


def _run_report(
    tmp_path: Path,
    jobs: list[dict[str, Any]],
    *,
    attempt: int = 1,
    run_conclusion: str = "failure",
    issues: list[dict[str, Any]] | None = None,
    exits: dict[str, int] | None = None,
    without: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[list[str]], Path]:
    """Run the step's literal script; return result, `gh` argvs and summary file."""
    exits = exits or {}
    # First match wins, and a posted body may quote a run URL: POSTs come first.
    payloads: dict[str, object] = {
        CREATE_ROUTE: {},
        COMMENT_ROUTE: {},
        LIST_ROUTE: issues or [],
        _jobs_route(attempt): {"total_count": len(jobs), "jobs": jobs},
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
    step_env = _step()["env"]
    env = {
        **_clean_git_env(),
        **shim_env(fake_bin),
        "GH_TOKEN": "fake-token",
        "REPO": REPO,
        "RUN_ID": str(RUN_ID),
        "RUN_ATTEMPT": str(attempt),
        "RUN_CONCLUSION": run_conclusion,
        "JOB_NAME": step_env["JOB_NAME"],
        "MAX_ATTEMPTS": step_env["MAX_ATTEMPTS"],
        "FAILURE_MARKER": step_env["FAILURE_MARKER"],
        "STALL_MARKER": step_env["STALL_MARKER"],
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


def _fields(call: list[str]) -> list[str]:
    return [call[i + 1] for i, arg in enumerate(call) if arg == "-f"]


def _created_body(call: list[str], title: str, marker: str) -> str:
    """The body, without its marker, of the issue *call* creates."""
    assert call[:4] == ["api", "-X", "POST", f"repos/{REPO}/issues"]
    fields = _fields(call)
    assert fields[0] == f"title={title}"
    assert fields[2:] == ["labels[]=infra", "labels[]=debt"]
    assert fields[1].startswith("body=")
    assert fields[1].endswith(f" {marker}")
    return fields[1].removeprefix("body=").removesuffix(f" {marker}")


def _comment_body(call: list[str], number: int) -> str:
    assert call[:4] == ["api", "-X", "POST", f"repos/{REPO}/issues/{number}/comments"]
    [field] = _fields(call)
    assert field.startswith("body=")
    return field.removeprefix("body=")


# --- Shape ---


def test_triggers_on_completed_weekly_runs() -> None:
    weekly_name = _load_workflow(WEEKLY_PATH)["name"]
    assert _on_block(_load_workflow(WORKFLOW_PATH)) == {
        "workflow_run": {"workflows": [weekly_name], "types": ["completed"]}
    }


def test_job_acts_only_on_this_repositorys_default_branch() -> None:
    assert " ".join(_workflow_job()["if"].split()) == (
        "github.event.workflow_run.head_branch == "
        "github.event.repository.default_branch && "
        "github.event.workflow_run.head_repository.full_name == github.repository && "
        "(github.event.workflow_run.event == 'schedule' || "
        "github.event.workflow_run.event == 'workflow_dispatch')"
    )


def test_only_the_job_holds_a_token_scope() -> None:
    workflow = _load_workflow(WORKFLOW_PATH)
    assert list(workflow["jobs"]) == [JOB_ID]
    assert workflow["permissions"] == {}
    assert _workflow_job()["permissions"] == {"actions": "write", "issues": "write"}


def test_concurrency_group_is_on_the_job() -> None:
    """At workflow level a run the job `if` skips would join the group too, and
    could cancel the pending report of a real failure."""
    assert "concurrency" not in _load_workflow(WORKFLOW_PATH)
    assert _workflow_job()["concurrency"] == {
        "group": "macos-weekly-report",
        "cancel-in-progress": False,
    }


def test_no_step_checks_out_or_uses_third_party_code() -> None:
    assert _workflow_job()["runs-on"] == "ubuntu-latest"
    assert [s for s in _workflow_job()["steps"] if "uses" in s] == []


def test_step_env_carries_every_run_value() -> None:
    assert _step()["shell"] == "bash"
    assert _step()["env"] == {
        "GH_TOKEN": "${{ secrets.GITHUB_TOKEN }}",
        "REPO": "${{ github.repository }}",
        "RUN_ID": "${{ github.event.workflow_run.id }}",
        "RUN_ATTEMPT": "${{ github.event.workflow_run.run_attempt }}",
        "RUN_CONCLUSION": "${{ github.event.workflow_run.conclusion }}",
        "JOB_NAME": _load_workflow(WEEKLY_PATH)["jobs"]["test-macos"]["name"],
        "MAX_ATTEMPTS": str(MAX_ATTEMPTS),
        "FAILURE_MARKER": FAILURE_MARKER,
        "STALL_MARKER": STALL_MARKER,
    }


def test_script_is_injection_free() -> None:
    assert "${{" not in _step()["run"]


@pytest.mark.parametrize("path", [WEEKLY_PATH, WORKFLOW_PATH], ids=lambda p: p.name)
def test_readme_documents_the_workflow(path: Path) -> None:
    rows = [
        line
        for line in README_PATH.read_text(encoding="utf-8").splitlines()
        if line.startswith(f"| `{path.name}` |")
    ]
    assert len(rows) == 1, rows


# --- Stall within the retry bound ---


@pytest.mark.parametrize(
    ("attempt", "jobs"),
    [
        pytest.param(1, [STALL], id="attempt-1"),
        pytest.param(1, [_job(MACOS_JOB, runner_name=None)], id="runner-name-null"),
        pytest.param(1, [FAILED | {"name": UBUNTU_JOB}, STALL], id="other-job-first"),
        pytest.param(2, ATTEMPT_2_JOBS, id="attempt-2-captured"),
        pytest.param(3, [STALL], id="attempt-3"),
        pytest.param(MAX_ATTEMPTS - 1, [STALL], id="last-retry"),
    ],
)
def test_stall_within_the_bound_only_reruns_the_job(
    tmp_path: Path, attempt: int, jobs: list[dict[str, Any]]
) -> None:
    stall = next(job for job in jobs if job["name"] == MACOS_JOB)

    result, calls, summary = _run_report(tmp_path, jobs, attempt=attempt)

    assert result.returncode == 0, result.stderr
    assert calls[0][:2] == [
        "api",
        f"repos/{REPO}/actions/runs/{RUN_ID}/attempts/{attempt}/jobs?per_page=100",
    ]
    assert calls[1:] == [_rerun_call(stall)]
    line = f"Re-ran stalled job {stall['id']} of run {RUN_ID}."
    assert line in result.stdout
    assert summary.read_text(encoding="utf-8") == f"{line}\n"


# --- Stall report ---


@pytest.mark.parametrize(
    ("attempt", "run_conclusion"),
    [
        pytest.param(MAX_ATTEMPTS, "failure", id="at-the-bound"),
        pytest.param(MAX_ATTEMPTS + 1, "failure", id="past-the-bound"),
        pytest.param(1, "cancelled", id="someone-cancelled-a-queued-run"),
    ],
)
def test_stall_without_a_retry_left_creates_the_stall_issue(
    tmp_path: Path, attempt: int, run_conclusion: str
) -> None:
    result, calls, summary = _run_report(
        tmp_path, [STALL], attempt=attempt, run_conclusion=run_conclusion
    )

    assert result.returncode == 0, result.stderr
    [post] = _posts(calls)
    body = _created_body(post, STALL_TITLE, STALL_MARKER)
    assert f"`{MACOS_JOB}`" in body
    assert "No test ran" in body
    assert f"attempt {attempt} of [this run]({_run_url(attempt)})" in body
    assert f"`gh run rerun --job {STALL['id']}`" in body
    assert summary.read_text(encoding="utf-8") == f"{body}\n"


def test_failed_rerun_reports_the_stall_and_fails(tmp_path: Path) -> None:
    result, calls, _ = _run_report(tmp_path, [STALL], exits={RERUN_ROUTE: 1})

    assert result.returncode == 1
    command = f"gh run rerun --job {STALL['id']}"
    assert "::error::" in result.stdout
    assert command in result.stdout
    rerun, create = _posts(calls)
    assert rerun == _rerun_call(STALL)
    assert command in _created_body(create, STALL_TITLE, STALL_MARKER)


# --- Failure report ---


@pytest.mark.parametrize("attempt", [1, MAX_ATTEMPTS])
@pytest.mark.parametrize(
    ("jobs", "conclusion"),
    [
        pytest.param([FAILED], "failure", id="test-failure"),
        pytest.param(
            [FAILED | {"conclusion": "cancelled"}], "cancelled", id="cancelled-mid-run"
        ),
        pytest.param(
            [_job(MACOS_JOB, runner_name=RUNNER)], "cancelled", id="runner-no-steps"
        ),
        pytest.param([_job(MACOS_JOB, steps=STEPS)], "cancelled", id="steps-no-runner"),
        pytest.param(
            [_job(MACOS_JOB, conclusion="failure")], "failure", id="failed-unstarted"
        ),
        pytest.param([FAILED | {"conclusion": "timed_out"}], "timed_out", id="timeout"),
        pytest.param([], "missing", id="no-jobs"),
        pytest.param([STALL | {"name": UBUNTU_JOB}], "missing", id="job-renamed"),
    ],
)
def test_any_other_outcome_creates_the_failure_issue(
    tmp_path: Path, jobs: list[dict[str, Any]], conclusion: str, attempt: int
) -> None:
    result, calls, summary = _run_report(tmp_path, jobs, attempt=attempt)

    assert result.returncode == 0, result.stderr
    [post] = _posts(calls)
    body = _created_body(post, FAILURE_TITLE, FAILURE_MARKER)
    assert f"`{MACOS_JOB}` did not pass" in body
    assert f"job conclusion: `{conclusion}`" in body
    assert f"attempt {attempt} of [this run]({_run_url(attempt)})" in body
    assert summary.read_text(encoding="utf-8") == f"{body}\n"


# --- Deduplication ---


@pytest.mark.parametrize(
    ("job", "own", "other"),
    [
        pytest.param(FAILED, FAILURE_ISSUE, STALL_ISSUE, id="failure"),
        pytest.param(STALL, STALL_ISSUE, FAILURE_ISSUE, id="stall"),
    ],
)
def test_open_issue_of_the_same_kind_gets_one_comment(
    tmp_path: Path, job: dict[str, Any], own: dict[str, Any], other: dict[str, Any]
) -> None:
    second = own | {"number": 5}

    result, calls, _ = _run_report(
        tmp_path, [job], attempt=MAX_ATTEMPTS, issues=[other, own, second]
    )

    assert result.returncode == 0, result.stderr
    [post] = _posts(calls)
    assert _run_url(MAX_ATTEMPTS) in _comment_body(post, own["number"])


@pytest.mark.parametrize(
    "issue",
    [
        pytest.param(
            FAILURE_ISSUE | {"user": {**FAILURE_ISSUE["user"], "login": "someone"}},
            id="quoted-by-a-person",
        ),
        pytest.param(
            FAILURE_ISSUE
            | {"pull_request": {"url": f"https://api.github.com/repos/{REPO}/pulls/7"}},
            id="pull-request",
        ),
        pytest.param(STALL_ISSUE, id="other-kind"),
        pytest.param(_issue(73, None), id="no-body"),
    ],
)
def test_unrelated_issue_does_not_suppress_the_report(
    tmp_path: Path, issue: dict[str, Any]
) -> None:
    result, calls, _ = _run_report(tmp_path, [FAILED], issues=[issue])

    assert result.returncode == 0, result.stderr
    [post] = _posts(calls)
    _created_body(post, FAILURE_TITLE, FAILURE_MARKER)


def test_issue_lookup_is_a_filtered_paginated_get(tmp_path: Path) -> None:
    _, calls, _ = _run_report(tmp_path, [FAILED])

    listing = calls[1]
    assert listing[:4] == ["api", "-X", "GET", f"repos/{REPO}/issues"]
    assert _fields(listing) == ["state=open", f"creator={BOT}", "per_page=100"]
    assert "--paginate" in listing


# --- Pass ---


def test_pass_comments_on_every_open_issue_of_either_kind(tmp_path: Path) -> None:
    second = FAILURE_ISSUE | {"number": 5}

    result, calls, _ = _run_report(
        tmp_path,
        [PASSED],
        run_conclusion="success",
        issues=[FAILURE_ISSUE, STALL_ISSUE, second],
    )

    assert result.returncode == 0, result.stderr
    posts = _posts(calls)
    assert len(posts) == 3, posts
    for post, number in zip(posts, (71, 5, 72), strict=True):
        body = _comment_body(post, number)
        assert f"`{MACOS_JOB}` passed" in body
        assert _run_url(1) in body
    assert not any("PATCH" in call for call in calls)


def test_pass_without_an_open_issue_posts_nothing(tmp_path: Path) -> None:
    result, calls, _ = _run_report(tmp_path, [PASSED], run_conclusion="success")

    assert result.returncode == 0, result.stderr
    assert _posts(calls) == []


# --- Errors ---


@pytest.mark.parametrize(
    ("route", "job", "issues"),
    [
        pytest.param(_jobs_route(1), FAILED, [], id="jobs"),
        pytest.param(LIST_ROUTE, FAILED, [], id="list-on-failure"),
        pytest.param(LIST_ROUTE, PASSED, [], id="list-on-pass"),
        pytest.param(CREATE_ROUTE, FAILED, [], id="create"),
        pytest.param(COMMENT_ROUTE, FAILED, [FAILURE_ISSUE], id="comment-on-failure"),
        pytest.param(COMMENT_ROUTE, PASSED, [FAILURE_ISSUE], id="comment-on-pass"),
    ],
)
def test_failed_api_call_fails_the_step(
    tmp_path: Path, route: str, job: dict[str, Any], issues: list[dict[str, Any]]
) -> None:
    result, calls, _ = _run_report(tmp_path, [job], issues=issues, exits={route: 1})

    assert result.returncode != 0
    # Nothing runs after the failed call.
    assert route in " ".join(calls[-1])


@pytest.mark.parametrize(
    "name",
    [
        "REPO",
        "RUN_ID",
        "RUN_ATTEMPT",
        "RUN_CONCLUSION",
        "JOB_NAME",
        "MAX_ATTEMPTS",
        "FAILURE_MARKER",
        "STALL_MARKER",
    ],
)
def test_missing_step_env_fails_before_any_call(tmp_path: Path, name: str) -> None:
    result, calls, _ = _run_report(tmp_path, [STALL], without=name)

    assert result.returncode != 0
    assert name in result.stderr
    assert calls == []


@pytest.mark.parametrize("attempt", [1, MAX_ATTEMPTS])
def test_runs_outside_actions_without_a_step_summary(
    tmp_path: Path, attempt: int
) -> None:
    result, calls, _ = _run_report(
        tmp_path, [STALL], attempt=attempt, without="GITHUB_STEP_SUMMARY"
    )

    assert result.returncode == 0, result.stderr
    assert len(_posts(calls)) == 1, calls
