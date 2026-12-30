"""Guard tests for `.github/workflows/macos-weekly.yml` (#4553).

The macOS portability smoke suite runs once a week and on manual dispatch, never
on a pull request: hosted macOS runners are billed at ten times the Linux rate
and often stall. This workflow only runs the tests; `macos-weekly-report.yml`
(see `tests/test_macos_weekly_report_workflow.py`) retries stalls and reports.
"""

from __future__ import annotations

import re
import shlex
import tomllib
from pathlib import Path
from typing import Any

from tests._shared.workflow_text import _load_workflow, _on_block

ROOT = Path(__file__).parent.parent
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
WORKFLOW_PATH = WORKFLOWS_DIR / "macos-weekly.yml"
PYPROJECT = ROOT / "pyproject.toml"
TESTS_DIR = ROOT / "tests"

JOB_ID = "test-macos"
MACOS_RUNNER = "macos-latest"
CHECK_NAME = "test (macos-latest, 3.13)"
PLATFORM_MARKER = "platform_sensitive"


def _job() -> dict[str, Any]:
    job: dict[str, Any] = _load_workflow(WORKFLOW_PATH)["jobs"][JOB_ID]
    return job


def _argvs(prefix: list[str]) -> list[list[str]]:
    """Every step command of the job that starts with *prefix*."""
    argvs = [shlex.split(step["run"]) for step in _job()["steps"] if "run" in step]
    return [argv for argv in argvs if argv[: len(prefix)] == prefix]


def test_runs_weekly_and_on_manual_dispatch_only() -> None:
    assert _on_block(_load_workflow(WORKFLOW_PATH)) == {
        "schedule": [{"cron": "23 7 * * 0"}],
        "workflow_dispatch": None,
    }


def test_workflow_that_runs_repository_code_has_a_read_only_token() -> None:
    workflow = _load_workflow(WORKFLOW_PATH)
    assert workflow["name"] == "macOS Weekly"
    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in _job()


def test_the_only_job_is_the_unconditional_macos_job() -> None:
    assert list(_load_workflow(WORKFLOW_PATH)["jobs"]) == [JOB_ID]
    assert _job()["runs-on"] == MACOS_RUNNER
    assert _job()["name"] == CHECK_NAME
    assert "if" not in _job()


def test_job_runs_only_the_platform_subset_without_coverage() -> None:
    assert _argvs(["uv", "run"]) == [
        [
            "uv",
            "run",
            "pytest",
            "@tests/macos-smoke.txt",
            "--tb=short",
            "-m",
            PLATFORM_MARKER,
        ]
    ]


def test_job_installs_python_and_the_locked_lockfile() -> None:
    """With no `uv lock --check` in this job, `--locked` is what stops a stale
    lock from being silently re-resolved on the macOS runner."""
    assert _argvs(["uv", "python"]) == [["uv", "python", "install", "3.13"]]
    syncs = _argvs(["uv", "sync"])
    assert len(syncs) == 1, syncs
    assert "--locked" in syncs[0]
    assert "--extra" in syncs[0]


def test_no_other_workflow_has_a_macos_job() -> None:
    """Pins that no pull request runs a macOS job."""
    macos_jobs = [
        (path.name, job_id)
        for path in sorted(
            [*WORKFLOWS_DIR.glob("*.yml"), *WORKFLOWS_DIR.glob("*.yaml")]
        )
        for job_id, job in _load_workflow(path)["jobs"].items()
        # `str` covers a label list and a runner group as well as a plain label.
        if "macos" in str(job.get("runs-on", "")).lower()
        or "macos" in str(job.get("strategy", "")).lower()
    ]
    assert macos_jobs == [(WORKFLOW_PATH.name, JOB_ID)]


def test_macos_smoke_list_selects_individual_tests() -> None:
    # A directory or module would pull whole suites back onto the runner.
    nodes = (TESTS_DIR / "macos-smoke.txt").read_text(encoding="utf-8").splitlines()
    assert nodes
    for node in nodes:
        assert re.fullmatch(r"tests/test_\w+\.py::(?:\w+::)*test_\w+", node), node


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
