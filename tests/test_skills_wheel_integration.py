"""Build the real wheel, install it in a throwaway venv, run ``cw skills install``.

Pins three things a unit test cannot see: the force-include table ships every
tracked file (and never ``ship-it.md``), a wheel-file install records PEP 610
``archive_info`` (the shape the doctor classifier fixture copies), and on that
install ``cw skills install`` followed by ``cw doctor`` checks clean.

Run with ``uv run pytest tests/test_skills_wheel_integration.py -m integration``.
It needs the package index or a warm uv cache.
"""

from __future__ import annotations

import json
import os
import subprocess
import zipfile
from pathlib import Path

import pytest

from cw.skills_bundle import is_project_scoped
from tests._shared.git_repos import _clean_git_env
from tests._shared.workflow_text import _REPO_ROOT

pytestmark = pytest.mark.integration

_ROOTS = (".claude/agents", ".claude/skills", ".claude/scripts", ".claude/commands")
_TIMEOUT = 600


@pytest.mark.raw_git_allowed
def _tracked_files() -> list[str]:
    proc = subprocess.run(
        ["git", "ls-files", "-z", "--", *_ROOTS],
        cwd=_REPO_ROOT,
        env=_clean_git_env(),
        check=True,
        capture_output=True,
        text=True,
    )
    return [path for path in proc.stdout.split("\0") if path]


def _expected_members() -> set[str]:
    expected = {"cw/data/excluded-scripts.txt"}
    for path in _tracked_files():
        if path.startswith(".claude/commands/") and is_project_scoped(
            _REPO_ROOT / path
        ):
            continue
        expected.add("cw/data/" + path.removeprefix(".claude/"))
    return expected


def _env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("VIRTUAL_ENV")}
    env["HOME"] = str(home)
    # An inherited XDG home takes precedence over HOME for cw's state and
    # config. Keep the smoke check away from the operator's real queue.
    for category in ("CONFIG", "DATA", "STATE", "CACHE"):
        env.pop(f"XDG_{category}_HOME", None)
    return env


@pytest.fixture(scope="module")
def wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("dist")
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(out)],
        cwd=_REPO_ROOT,
        check=True,
        capture_output=True,
        timeout=_TIMEOUT,
    )
    (built,) = out.glob("*.whl")
    return built


def test_wheel_ships_every_tracked_file_and_never_ship_it(wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        members = set(archive.namelist())

    missing = _expected_members() - members
    assert not missing
    assert "cw/data/commands/ship-it.md" not in members


def test_installed_wheel_installs_skills_and_checks_clean(
    wheel: Path, tmp_path: Path
) -> None:
    venv = tmp_path / "venv"
    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    env = _env(home)
    subprocess.run(
        ["uv", "venv", str(venv)],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        timeout=_TIMEOUT,
    )
    subprocess.run(
        ["uv", "pip", "install", "--python", str(venv / "bin/python"), str(wheel)],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        timeout=_TIMEOUT,
    )
    (direct_url,) = venv.glob("lib/python*/site-packages/*.dist-info/direct_url.json")
    payload = json.loads(direct_url.read_text(encoding="utf-8"))
    assert payload["url"].startswith("file://")
    assert "archive_info" in payload

    cw_bin = str(venv / "bin/cw")
    install = subprocess.run(
        [cw_bin, "skills", "install"],
        cwd=cwd,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=_TIMEOUT,
    )
    assert install.returncode == 0, install.stderr
    claude = home / ".claude"
    assert os.access(claude / "scripts/prep_pr_state.py", os.X_OK)
    assert not (claude / "commands/ship-it.md").exists()

    # The validator launches the parser in a sibling skill. Neither script
    # can assume a checkout, a project in cwd, or uv on PATH.
    _check_installed_sentinel_helpers(venv, cwd, env, claude)

    doctor = subprocess.run(
        [cw_bin, "doctor", "--json"],
        cwd=cwd,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=_TIMEOUT,
    )
    checks = {c["name"]: c for c in json.loads(doctor.stdout)["checks"]}
    drift = checks["skills-commands-drift"]
    assert drift["ok"] is True, drift
    assert drift["warn"] is False, drift


def _check_installed_sentinel_helpers(
    venv: Path, cwd: Path, env: dict[str, str], claude: Path
) -> None:
    transcript = cwd / "empty.jsonl"
    transcript.touch()
    validator = claude / "skills/cw-validate-result/scripts/validate_sentinel.py"
    result = subprocess.run(
        [
            str(venv / "bin/python"),
            str(validator),
            "--transcript-path",
            str(transcript),
        ],
        cwd=cwd,
        env={**env, "PATH": str(venv / "bin"), "PYTHONPATH": ""},
        check=False,
        capture_output=True,
        text=True,
        timeout=_TIMEOUT,
    )
    assert result.returncode == 1, result.stderr
    assert not result.stderr
    assert json.loads(result.stdout)["outcome"] == "no_sentinel"
