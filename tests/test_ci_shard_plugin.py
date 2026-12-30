"""Tests for the in-repo CI shard plugin, `tests/_ci_shard_plugin.py` (#4327).

CI splits the Ubuntu unit suite into shards. These tests pin the three things
the partition gate relies on: the assignment function is stable and total, the
shards of a real pytest run are disjoint and cover the unsharded selection, and
the report checker fails closed on every inconsistent set of shard reports.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from tests._ci_shard_plugin import (
    NUM_SHARDS_OPT,
    REPORT_OPT,
    SHARD_INDEX_OPT,
    check_reports,
    main,
    pytest_collection_modifyitems,
    shard_of,
)
from tests._shared.workflow_text import _REPO_ROOT

PLUGIN = "tests._ci_shard_plugin"
INNER_TIMEOUT_S = 300
FLAGS_TOGETHER_MESSAGE = "--shard-index and --num-shards must be given together"

_INNER_CONFTEST = f'pytest_plugins = ["{PLUGIN}"]\n'
_INNER_INI = "[pytest]\nmarkers =\n    slow: deselected by -m in these tests\n"
_INNER_TESTS = """\
import pytest


@pytest.mark.parametrize("n", range(12))
def test_param(n):
    assert n >= 0


def test_plain_a():
    pass


def test_plain_b():
    pass


@pytest.mark.slow
def test_marked_out():
    raise AssertionError("deselected by -m, must never run")
"""


def _inner_project(root: Path) -> Path:
    inner = root / "inner"
    inner.mkdir(parents=True)
    (inner / "conftest.py").write_text(_INNER_CONFTEST)
    (inner / "pytest.ini").write_text(_INNER_INI)
    (inner / "test_inner.py").write_text(_INNER_TESTS)
    return inner


def _pytest(inner: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run pytest on the inner project from the repo root (seeded-violation pattern)."""
    # An inherited `-q` would double the one `_collected_ids` passes and change
    # the output it parses.
    env = {key: value for key, value in os.environ.items() if key != "PYTEST_ADDOPTS"}
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(inner / "pytest.ini"),
            "--rootdir",
            str(inner),
            "-p",
            "no:cacheprovider",
            "--color=no",
            "-m",
            "not slow",
            *args,
            str(inner),
        ],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=INNER_TIMEOUT_S,
        check=False,
    )


def _collected_ids(inner: Path, *args: str) -> list[str]:
    result = _pytest(inner, "--collect-only", "-q", *args)
    assert result.returncode == 0, result.stdout + result.stderr
    return [line.strip() for line in result.stdout.splitlines() if "::" in line]


def _passed_ids(inner: Path, *args: str) -> list[str]:
    """Node ids that really ran and passed, from the `-rA` summary.

    The summary prints paths relative to the invocation directory, not to
    rootdir as `--collect-only` does, so the directory prefix is dropped.
    """
    result = _pytest(inner, "-rA", *args)
    assert result.returncode == 0, result.stdout + result.stderr
    return [
        line.removeprefix("PASSED ").strip().rsplit("/", 1)[-1]
        for line in result.stdout.splitlines()
        if line.startswith("PASSED ")
    ]


# ---------------------------------------------------------------------------
# shard_of: a pure, stable assignment
# ---------------------------------------------------------------------------


def test_shard_of_has_known_values() -> None:
    """Pinned values: a switch to the salted builtin `hash()` would move these."""
    assert shard_of("tests/test_a.py::test_x", 6) == 2
    assert shard_of("tests/test_ci_workflow.py::test_foo[1-2]", 6) == 2
    assert shard_of("tests/test_ci_workflow.py::test_foo[1-2]", 4) == 4
    assert shard_of("cw/a::b", 6) == 4


def test_shard_of_is_always_in_range() -> None:
    nodeids = [f"tests/test_mod_{i}.py::test_case[{i}]" for i in range(500)]
    for num_shards in range(1, 7):
        for nodeid in nodeids:
            assert 1 <= shard_of(nodeid, num_shards) <= num_shards


def test_shards_of_a_synthetic_list_are_disjoint_and_cover_it() -> None:
    nodeids = [f"tests/test_mod_{i}.py::test_case[{i}]" for i in range(300)]
    num_shards = 6
    buckets: dict[int, list[str]] = {shard: [] for shard in range(1, num_shards + 1)}
    for nodeid in nodeids:
        buckets[shard_of(nodeid, num_shards)].append(nodeid)
    assert sum(len(bucket) for bucket in buckets.values()) == len(nodeids)
    flattened = [nodeid for bucket in buckets.values() for nodeid in bucket]
    assert sorted(flattened) == sorted(nodeids)
    assert all(buckets[shard] for shard in buckets), "a shard got no ids"


# ---------------------------------------------------------------------------
# Real pytest runs
# ---------------------------------------------------------------------------


def test_inert_by_default_runs_every_selected_test(tmp_path: Path) -> None:
    inner = _inner_project(tmp_path)
    unsharded = _collected_ids(inner)
    assert len(unsharded) == 14, unsharded
    assert not any("test_marked_out" in nodeid for nodeid in unsharded)
    assert sorted(_passed_ids(inner)) == sorted(unsharded)


@pytest.mark.parametrize("xdist_args", [[], ["-n", "2"]], ids=["serial", "xdist"])
def test_each_shard_runs_a_disjoint_part_and_the_union_is_the_suite(
    tmp_path: Path, xdist_args: list[str]
) -> None:
    inner = _inner_project(tmp_path)
    unsharded = _collected_ids(inner)
    num_shards = 3
    union: list[str] = []
    for shard in range(1, num_shards + 1):
        report = tmp_path / f"report-{shard}.json"
        ids = _passed_ids(
            inner,
            *xdist_args,
            SHARD_INDEX_OPT,
            str(shard),
            NUM_SHARDS_OPT,
            str(num_shards),
            f"{REPORT_OPT}={report}",
        )
        union.extend(ids)
        assert json.loads(report.read_text())["shard"] == shard
    assert len(union) == len(set(union)), "an id ran on two shards"
    assert sorted(union) == sorted(unsharded)


def test_xdist_writes_one_report_and_collects_the_same_tests(tmp_path: Path) -> None:
    inner = _inner_project(tmp_path / "xdist")
    report_dir = tmp_path / "reports"
    report = report_dir / "report-1.json"
    result = _pytest(
        inner,
        "-n",
        "2",
        SHARD_INDEX_OPT,
        "1",
        NUM_SHARDS_OPT,
        "2",
        f"{REPORT_OPT}={report}",
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "Different tests were collected" not in output, output
    assert report.is_file(), "report directory was not created"
    assert sorted(p.name for p in report_dir.iterdir()) == ["report-1.json"]


def test_report_path_in_a_directory_that_does_not_exist_yet(tmp_path: Path) -> None:
    inner = _inner_project(tmp_path)
    report = tmp_path / "not" / "yet" / "there" / "report-1.json"
    shard_args = (SHARD_INDEX_OPT, "1", NUM_SHARDS_OPT, "2")
    _collected_ids(inner, *shard_args, f"{REPORT_OPT}={report}")
    payload = json.loads(report.read_text())
    assert payload["num_shards"] == 2
    assert payload["shard"] == 1
    assert payload["total"] == 14
    assert payload["selected"] == len(_collected_ids(inner, *shard_args))


def test_dropped_tests_are_reported_as_deselected(tmp_path: Path) -> None:
    """The log must say how much of the suite this shard left to the others."""
    inner = _inner_project(tmp_path)
    shard_args = (SHARD_INDEX_OPT, "1", NUM_SHARDS_OPT, "2")
    kept = len(_collected_ids(inner, *shard_args))
    result = _pytest(inner, *shard_args)
    # 15 tests in the module, one of them already deselected by `-m`.
    assert f"{kept} passed, {15 - kept} deselected" in result.stdout, result.stdout


# Literal flag names on purpose: these cases pin the public spelling that `ci.yml`
# passes, alongside the message text that names the flags.
@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--shard-index", "1"], FLAGS_TOGETHER_MESSAGE),
        (["--num-shards", "2"], FLAGS_TOGETHER_MESSAGE),
        (
            ["--shard-index", "0", "--num-shards", "2"],
            "shard index 0 is outside 1..2",
        ),
        (
            ["--shard-index", "3", "--num-shards", "2"],
            "shard index 3 is outside 1..2",
        ),
        (
            ["--shard-index", "1", "--num-shards", "0"],
            "shard index 1 is outside 1..0",
        ),
        (
            ["--shard-report=report-1.json"],
            "--shard-report needs --shard-index and --num-shards",
        ),
    ],
)
def test_bad_shard_flags_are_usage_errors(
    tmp_path: Path, extra: list[str], message: str
) -> None:
    inner = _inner_project(tmp_path)
    result = _pytest(inner, *extra)
    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, output
    assert message in output, output


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_outer_session_registers_the_plugin(request: pytest.FixtureRequest) -> None:
    assert request.config.pluginmanager.hasplugin(PLUGIN)


# ---------------------------------------------------------------------------
# check_reports: the partition gate fails closed
# ---------------------------------------------------------------------------


def _write_consistent(directory: Path, num_shards: int = 3, total: int = 10) -> None:
    """A consistent shard set: selected counts partition `total`."""
    base, extra = divmod(total, num_shards)
    for shard in range(1, num_shards + 1):
        selected = base + (1 if shard <= extra else 0)
        payload = {
            "num_shards": num_shards,
            "shard": shard,
            "total": total,
            "digest": "d" * 64,
            "selected": selected,
        }
        (directory / f"report-{shard}.json").write_text(json.dumps(payload))
        (directory / f"coverage-{shard}").write_text("coverage data")


def _edit_report(directory: Path, file_index: int, **changes: Any) -> None:
    path = directory / f"report-{file_index}.json"
    payload = json.loads(path.read_text())
    payload.update(changes)
    path.write_text(json.dumps(payload))


@pytest.mark.parametrize(
    ("workerinput", "writes"),
    [({"workerid": "gw0"}, True), ({"workerid": "gw1"}, False), (None, True)],
    ids=["gw0", "gw1", "no-xdist"],
)
def test_collection_hook_writes_the_report_from_one_process_only(
    tmp_path: Path, workerinput: dict[str, str] | None, writes: bool
) -> None:
    """Every xdist worker writes identical content to one path, so a second writer
    is invisible to a `-n 2` run: drive the real hook as each process instead."""
    report = tmp_path / "report-1.json"
    options = {
        SHARD_INDEX_OPT: 1,
        NUM_SHARDS_OPT: 2,
        REPORT_OPT: str(report),
    }
    config: Any = SimpleNamespace(
        getoption=options.__getitem__,
        hook=MagicMock(),
    )
    if workerinput is not None:
        config.workerinput = workerinput
    items: Any = [SimpleNamespace(nodeid=f"test_x.py::test_{n}") for n in range(8)]

    pytest_collection_modifyitems(config, items)

    assert report.exists() is writes


def test_check_reports_passes_on_a_consistent_set(tmp_path: Path) -> None:
    _write_consistent(tmp_path)
    assert check_reports(tmp_path) == []


def test_check_reports_fails_on_an_empty_directory(tmp_path: Path) -> None:
    assert check_reports(tmp_path)


def test_check_reports_fails_on_a_missing_shard(tmp_path: Path) -> None:
    _write_consistent(tmp_path)
    (tmp_path / "report-2.json").unlink()
    problems = check_reports(tmp_path)
    assert any("missing" in problem for problem in problems), problems


def test_check_reports_fails_on_a_duplicate_index(tmp_path: Path) -> None:
    _write_consistent(tmp_path)
    _edit_report(tmp_path, 3, shard=2)
    problems = check_reports(tmp_path)
    assert any("duplicate" in problem for problem in problems), problems


@pytest.mark.parametrize(
    ("field", "value"),
    [("num_shards", 4), ("total", 11), ("digest", "e" * 64)],
)
def test_check_reports_fails_when_shards_disagree(
    tmp_path: Path, field: str, value: object
) -> None:
    _write_consistent(tmp_path)
    _edit_report(tmp_path, 2, **{field: value})
    assert check_reports(tmp_path), field


def test_check_reports_fails_on_zero_total(tmp_path: Path) -> None:
    _write_consistent(tmp_path, num_shards=2, total=0)
    problems = check_reports(tmp_path)
    assert any("total" in problem for problem in problems), problems


def test_check_reports_fails_when_selected_does_not_sum_to_total(
    tmp_path: Path,
) -> None:
    _write_consistent(tmp_path)
    _edit_report(tmp_path, 1, selected=99)
    problems = check_reports(tmp_path)
    assert any("selected" in problem for problem in problems), problems


def _report_text(**changes: object) -> str:
    """One shard that is the whole suite, with *changes* applied."""
    payload: dict[str, object] = {
        "num_shards": 1,
        "shard": 1,
        "total": 1,
        "digest": "d" * 64,
        "selected": 1,
    }
    return json.dumps({**payload, **changes})


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "unreadable"),
        ("[]", "not a JSON object"),
        (_report_text(total="1"), "field 'total' is missing or not a int"),
        (_report_text(digest=None), "field 'digest' is missing or not a str"),
        (_report_text(selected=True), "field 'selected' is missing or not a int"),
    ],
    ids=["not-json", "not-an-object", "wrong-type", "null", "bool-for-int"],
)
def test_check_reports_names_a_malformed_report(
    tmp_path: Path, content: str, message: str
) -> None:
    (tmp_path / "report-1.json").write_text(content)
    problems = check_reports(tmp_path)
    assert len(problems) == 1, problems
    assert problems[0].startswith("report-1.json: "), problems
    assert message in problems[0], problems


def test_check_reports_ignores_coverage_files(tmp_path: Path) -> None:
    _write_consistent(tmp_path)
    (tmp_path / "coverage-9").write_text("not a report")
    assert check_reports(tmp_path) == []


# ---------------------------------------------------------------------------
# The `python -m tests._ci_shard_plugin` entry point: its exit status is the gate
# ---------------------------------------------------------------------------


def _run_main(directory: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", PLUGIN, str(directory)],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=INNER_TIMEOUT_S,
        check=False,
    )


def test_entry_point_needs_exactly_one_directory() -> None:
    assert main([]) == 2
    assert main(["a", "b"]) == 2


def test_entry_point_exits_zero_on_a_consistent_directory(tmp_path: Path) -> None:
    _write_consistent(tmp_path)
    result = _run_main(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_entry_point_exits_nonzero_and_names_the_problem(tmp_path: Path) -> None:
    _write_consistent(tmp_path)
    (tmp_path / "report-1.json").unlink()
    result = _run_main(tmp_path)
    assert result.returncode != 0
    assert "missing" in result.stdout + result.stderr
