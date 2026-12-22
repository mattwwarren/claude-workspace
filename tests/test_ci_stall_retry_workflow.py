"""Guard tests for `.github/workflows/ci-stall-retry.yml` (#4496).

A macOS job that no hosted runner ever acquires ends `cancelled` with no runner
and no steps, and the run concludes `failure`. The workflow re-runs that one
job up to a bound of run attempts (#4521), then says so in one PR comment and
fails. These tests execute the step's literal `run:` block against a routed `gh`
fake that applies the step's own `--jq` filters.

The job, run, pull and comment records are captured `gh api` responses
(`tests/fixtures/gh_api_ci_stall_*.json`; only personal values are redacted).
Each case derives from a captured record by overriding only the fields it names.
"""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from cw.pr_hydrate.attention import _comment_body_is_blocking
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

BOT = "github-actions[bot]"
MAX_ATTEMPTS = 5

RUNS_ROUTE = "/workflows/ci.yml/runs"
RERUN_ROUTE = "/rerun"


def _jobs_route(attempt: int) -> str:
    return f"/attempts/{attempt}/jobs"


def _fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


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
HEAD_OWNER = CURRENT["head_repository"]["owner"]["login"]
ATTEMPT_2_JOBS = _fixture("gh_api_ci_stall_jobs_attempt2.json")["jobs"]
PULLS = _fixture("gh_api_ci_stall_pulls.json")
PR_NUMBER = PULLS[0]["number"]
COMMENTS = _fixture("gh_api_ci_stall_comments.json")
MARKER = f"<!-- ci-stall-exhausted:{RUN_ID} -->"
PULLS_ROUTE = f"repos/{REPO}/pulls -f"
COMMENTS_ROUTE = "/comments?per_page"
COMMENT_POST_ROUTE = f"-X POST repos/{REPO}/issues/"
RUN_URL = f"https://github.com/{REPO}/actions/runs/{RUN_ID}"


def _comment(login: str, body: str) -> dict[str, Any]:
    """The captured bot comment, with only its author and body changed."""
    record: dict[str, Any] = copy.deepcopy(COMMENTS[0])
    record["user"]["login"] = login
    record["body"] = body
    return record


def _pull_from(full_name: str) -> dict[str, Any]:
    """The captured pull, with only its head repository changed."""
    record: dict[str, Any] = copy.deepcopy(PULLS[0])
    record["head"]["repo"]["full_name"] = full_name
    return record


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
    attempt: int = 1,
    pulls: list[dict[str, Any]] | None = None,
    comments: list[dict[str, Any]] | None = None,
    exits: dict[str, int] | None = None,
    without: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[list[str]], Path]:
    """Run the step's literal script; return result, `gh` argvs and summary file."""
    exits = exits or {}
    payloads: dict[str, object] = {
        COMMENT_POST_ROUTE: {},
        COMMENTS_ROUTE: COMMENTS if comments is None else comments,
        PULLS_ROUTE: PULLS if pulls is None else pulls,
        _jobs_route(attempt): {"total_count": len(jobs), "jobs": jobs},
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
        "HEAD_OWNER": HEAD_OWNER,
        "JOB_NAME": _step()["env"]["JOB_NAME"],
        "RUN_ATTEMPT": str(attempt),
        "MAX_ATTEMPTS": _step()["env"]["MAX_ATTEMPTS"],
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


def test_job_runs_for_every_failed_pull_request_attempt() -> None:
    assert " ".join(_workflow_job()["if"].split()) == (
        "github.event.workflow_run.event == 'pull_request' && "
        "github.event.workflow_run.conclusion == 'failure'"
    )


def test_only_the_job_holds_a_token_scope() -> None:
    assert _load_workflow(WORKFLOW_PATH)["permissions"] == {}
    assert _workflow_job()["permissions"] == {
        "actions": "write",
        "pull-requests": "write",
    }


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
        "HEAD_OWNER": "${{ github.event.workflow_run.head_repository.owner.login }}",
        "JOB_NAME": _load_workflow(CI_PATH)["jobs"]["test-macos"]["name"],
        "RUN_ATTEMPT": "${{ github.event.workflow_run.run_attempt }}",
        "MAX_ATTEMPTS": str(MAX_ATTEMPTS),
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


@pytest.mark.parametrize("route", [_jobs_route(1), RUNS_ROUTE])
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


# --- Retry bound ---


def _comment_posts(calls: list[list[str]]) -> list[list[str]]:
    return [call for call in _posts(calls) if "/issues/" in call[3]]


def _posted_body(calls: list[list[str]]) -> str:
    [post] = _comment_posts(calls)
    assert post[:5] == [
        "api",
        "-X",
        "POST",
        f"repos/{REPO}/issues/{PR_NUMBER}/comments",
        "-f",
    ]
    assert post[5].startswith("body=")
    return post[5].removeprefix("body=")


@pytest.mark.parametrize(
    ("attempt", "jobs"),
    [
        pytest.param(1, [STALL], id="attempt-1"),
        pytest.param(2, ATTEMPT_2_JOBS, id="attempt-2-captured"),
        pytest.param(3, [STALL], id="attempt-3"),
        pytest.param(MAX_ATTEMPTS - 1, [STALL], id="last-retry"),
    ],
)
def test_stall_within_the_bound_is_retried(
    tmp_path: Path, attempt: int, jobs: list[dict[str, Any]]
) -> None:
    stall = next(job for job in jobs if job["name"] == MACOS_JOB)

    result, calls, _ = _run_retry(tmp_path, jobs, attempt=attempt)

    assert result.returncode == 0, result.stderr
    assert calls[0][1] == (
        f"repos/{REPO}/actions/runs/{RUN_ID}/attempts/{attempt}/jobs?per_page=100"
    )
    assert _posts(calls) == [_rerun_call(stall)]
    assert len(calls) == 3, calls


@pytest.mark.parametrize("attempt", [MAX_ATTEMPTS, MAX_ATTEMPTS + 1])
def test_stall_past_the_bound_comments_and_fails(tmp_path: Path, attempt: int) -> None:
    result, calls, summary = _run_retry(tmp_path, [STALL], attempt=attempt)

    assert result.returncode == 1, result.stderr
    line = (
        f"{MACOS_JOB} got no runner on attempt {attempt} of run {RUN_ID} and no "
        "automatic retry is left. This is a runner stall, not a test failure."
    )
    assert f"::error title=macOS runner stall::{line}" in result.stdout
    assert summary.read_text(encoding="utf-8") == f"{line}\n"
    assert len(_posts(calls)) == 1, calls
    assert MARKER in _posted_body(calls)


def test_comment_names_the_job_run_and_manual_command(tmp_path: Path) -> None:
    _, calls, _ = _run_retry(tmp_path, [STALL], attempt=MAX_ATTEMPTS)

    body = _posted_body(calls)
    assert body.startswith("**macOS runner stall, not a test failure.** ")
    assert f"`{MACOS_JOB}`" in body
    assert f"on attempt {MAX_ATTEMPTS} of [this CI run]({RUN_URL})" in body
    assert f"`gh run rerun --job {STALL['id']}`" in body
    assert body.endswith(MARKER)
    assert not _comment_body_is_blocking(body)


def test_pr_and_comment_lookups_are_scoped(tmp_path: Path) -> None:
    _, calls, _ = _run_retry(tmp_path, [STALL], attempt=MAX_ATTEMPTS)

    pulls, listing = calls[2], calls[3]
    assert pulls[:4] == ["api", "-X", "GET", f"repos/{REPO}/pulls"]
    pairs = [pulls[i + 1] for i, arg in enumerate(pulls) if arg == "-f"]
    assert pairs == [f"head={HEAD_OWNER}:{HEAD_BRANCH}", "state=open"]
    assert listing[:3] == [
        "api",
        f"repos/{REPO}/issues/{PR_NUMBER}/comments?per_page=100",
        "--paginate",
    ]


@pytest.mark.parametrize(
    "comments",
    [
        pytest.param([], id="no-comments"),
        pytest.param([_comment("someone", f"quoting {MARKER}")], id="quoted-by-user"),
        pytest.param(
            [_comment(BOT, "<!-- ci-stall-exhausted:1 -->")], id="another-runs-marker"
        ),
    ],
)
def test_comment_is_posted_unless_the_bot_marked_this_run(
    tmp_path: Path, comments: list[dict[str, Any]]
) -> None:
    result, calls, _ = _run_retry(
        tmp_path, [STALL], attempt=MAX_ATTEMPTS, comments=comments
    )

    assert result.returncode == 1, result.stderr
    assert MARKER in _posted_body(calls)


def test_comment_is_posted_once_per_run(tmp_path: Path) -> None:
    comments = [*COMMENTS, _comment(BOT, f"stalled {MARKER}")]

    result, calls, _ = _run_retry(
        tmp_path, [STALL], attempt=MAX_ATTEMPTS + 1, comments=comments
    )

    assert result.returncode == 1, result.stderr
    assert "::error title=macOS runner stall::" in result.stdout
    assert _posts(calls) == []


@pytest.mark.parametrize("attempt", [1, 2, MAX_ATTEMPTS])
def test_real_failure_is_never_retried_or_commented(
    tmp_path: Path, attempt: int
) -> None:
    failed = _job(MACOS_JOB, conclusion="failure", runner_name=RUNNER, steps=STEPS)

    result, calls, _ = _run_retry(tmp_path, [failed], attempt=attempt)

    assert result.returncode == 0, result.stderr
    assert len(calls) == 1, calls


def test_superseded_run_past_the_bound_is_not_commented(tmp_path: Path) -> None:
    newer = _run_record(run_number=RUN_NUMBER + 1)

    result, calls, _ = _run_retry(
        tmp_path, [STALL], [newer, CURRENT], attempt=MAX_ATTEMPTS
    )

    assert result.returncode == 0, result.stderr
    assert "superseded" in result.stdout
    assert _posts(calls) == []


@pytest.mark.parametrize(
    "pulls",
    [
        pytest.param([], id="no-open-pr"),
        pytest.param([_pull_from("someone/fork")], id="same-branch-other-repo"),
    ],
)
def test_no_matching_pr_fails_without_a_comment(
    tmp_path: Path, pulls: list[dict[str, Any]]
) -> None:
    result, calls, _ = _run_retry(tmp_path, [STALL], attempt=MAX_ATTEMPTS, pulls=pulls)

    assert result.returncode == 1, result.stderr
    assert f"No open PR for {HEAD_BRANCH}; no comment posted." in result.stdout
    assert len(calls) == 3, calls


@pytest.mark.parametrize("route", [PULLS_ROUTE, COMMENTS_ROUTE, COMMENT_POST_ROUTE])
def test_failed_call_past_the_bound_still_names_the_cause(
    tmp_path: Path, route: str
) -> None:
    result, calls, _ = _run_retry(
        tmp_path, [STALL], attempt=MAX_ATTEMPTS, exits={route: 1}
    )

    assert result.returncode != 0
    assert "::error title=macOS runner stall::" in result.stdout
    assert len(_posts(calls)) == (1 if route == COMMENT_POST_ROUTE else 0)


def test_past_the_bound_outside_actions_without_a_step_summary(
    tmp_path: Path,
) -> None:
    result, calls, _ = _run_retry(
        tmp_path, [STALL], attempt=MAX_ATTEMPTS, without="GITHUB_STEP_SUMMARY"
    )

    assert result.returncode == 1, result.stderr
    assert MARKER in _posted_body(calls)
