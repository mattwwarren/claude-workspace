"""Tests for .claude/scripts/prep_pr_finalize.py monitor invocation.

Uses importlib to load the script directly (it lives outside the src/ tree),
following tests/test_prep_pr_state.py's convention.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from cw.changelog_sync import sync_changelog
from tests import _review_monitor_helpers as rm_helpers
from tests._changelog_cut_helpers import (
    CL_MAIN,
    ReleaseMovedRepo,
    commit_files,
    cut_straddle_repo,
)
from tests._shared.cli_preflight import _write_project_config_yaml
from tests._shared.cpu_bounds import run_within_cpu_budget
from tests._shared.git_repos import git_in
from tests._shared.secret_cut_cases import NEXT_LINE_SECRET_CASES, NEXT_LINE_VALUE
from tests._tool_fakes import (
    ARM_VIEW_ARMED,
    ARM_VIEW_OPEN,
    ReadyGh,
    assert_gh_calls,
    gh_calls,
    shim_env,
    stub_gh_arm,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / ".claude" / "scripts" / "prep_pr_finalize.py"


def _load_module() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("prep_pr_finalize", _SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("prep_pr_finalize", mod)
    spec.loader.exec_module(mod)
    return mod


_mod = _load_module()


def test_review_monitor_direct_exec_clean_exit(tmp_path: Path) -> None:
    """review_monitor.py must be directly executable on Linux (correct shebang)."""
    result = subprocess.run(
        [str(_mod.MONITOR_SCRIPT), "status", "--repo", "fake/repo", "--json"],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "GLOBAL_CLAUDE_REVIEW_MONITOR_DIR": str(tmp_path)},
    )
    assert result.returncode == 0, result.stderr
    json.loads(result.stdout)


def test_review_monitor_shebang_is_env_python3() -> None:
    """review_monitor.py's shebang uses env python3, not a Homebrew-only path."""
    review_monitor = _REPO_ROOT / ".claude" / "scripts" / "review_monitor.py"
    with review_monitor.open() as f:
        first_line = f.readline()
    assert first_line == "#!/usr/bin/env python3\n"


def test_monitor_call_site_uses_sys_executable(monkeypatch: pytest.MonkeyPatch) -> None:
    """check_monitor_registered invokes review_monitor.py via sys.executable."""
    calls: list[list[str]] = []

    repo_view_result = subprocess.CompletedProcess(
        args=[], returncode=0, stdout="owner/repo\n", stderr=""
    )
    monitor_status_result = subprocess.CompletedProcess(
        args=[],
        returncode=0,
        stdout=json.dumps({"monitored": {"owner/repo#7": {}}}),
        stderr="",
    )

    def _fake_run(
        cmd: list[str], check: bool = False, capture: bool = True
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if len(calls) == 1:
            return repo_view_result
        return monitor_status_result

    monkeypatch.setattr(_mod, "run", _fake_run)

    summary = _mod.ShipSummary()
    summary.pr_number = 7

    result = _mod.check_monitor_registered(summary, required=True)

    assert result.passed is True
    assert len(calls) == 2
    assert calls[1] == [
        sys.executable,
        str(_mod.MONITOR_SCRIPT),
        "status",
        "--repo",
        "owner/repo",
        "--json",
    ]


def test_monitor_registered_catches_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    """An OSError raised invoking review_monitor.py is caught, not propagated."""
    calls: list[list[str]] = []
    repo_view_result = subprocess.CompletedProcess(
        args=[], returncode=0, stdout="owner/repo\n", stderr=""
    )

    def _fake_run(
        cmd: list[str], check: bool = False, capture: bool = True
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if len(calls) == 1:
            return repo_view_result
        msg = "[Errno 2] No such file or directory: 'review_monitor.py'"
        raise OSError(msg)

    monkeypatch.setattr(_mod, "run", _fake_run)

    summary = _mod.ShipSummary()
    summary.pr_number = 7

    result = _mod.check_monitor_registered(summary, required=True)

    assert result.passed is False
    assert result.required is True
    assert "No such file or directory" in result.detail


# --- pr.auto_merge config gating (#2046) ---


def test_resolve_project_config_auto_merge_absent_file(tmp_path: Path) -> None:
    """No .claude/project-config.yaml at all -> None (unknown, not False)."""
    config_path = tmp_path / ".claude" / "project-config.yaml"
    assert _mod.resolve_project_config_auto_merge(config_path) is None


def test_resolve_project_config_auto_merge_false(tmp_path: Path) -> None:
    _write_project_config_yaml(tmp_path, "pr:\n  auto_merge: false\n")
    config_path = tmp_path / ".claude" / "project-config.yaml"
    assert _mod.resolve_project_config_auto_merge(config_path) is False


def test_resolve_project_config_auto_merge_without_source_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An installed standalone script still honors a disabled project config."""
    monkeypatch.setattr(_mod, "_project_config", None)
    _write_project_config_yaml(tmp_path, "pr:\n  auto_merge: false\n")
    config_path = tmp_path / ".claude" / "project-config.yaml"
    assert _mod.resolve_project_config_auto_merge(config_path) is False


def test_resolve_project_config_auto_merge_true(tmp_path: Path) -> None:
    _write_project_config_yaml(tmp_path, "pr:\n  auto_merge: true\n")
    config_path = tmp_path / ".claude" / "project-config.yaml"
    assert _mod.resolve_project_config_auto_merge(config_path) is True


def test_resolve_project_config_auto_merge_key_absent(tmp_path: Path) -> None:
    """Valid YAML, but no pr/auto_merge key -> None."""
    _write_project_config_yaml(tmp_path, "tracking:\n  primary:\n    system: github\n")
    config_path = tmp_path / ".claude" / "project-config.yaml"
    assert _mod.resolve_project_config_auto_merge(config_path) is None


def test_resolve_project_config_auto_merge_malformed_yaml(tmp_path: Path) -> None:
    """Unparseable YAML -> None, no exception raised."""
    _write_project_config_yaml(tmp_path, "pr:\n  auto_merge: [false\n  unterminated")
    config_path = tmp_path / ".claude" / "project-config.yaml"
    assert _mod.resolve_project_config_auto_merge(config_path) is None


def test_resolve_project_config_auto_merge_non_dict_root(tmp_path: Path) -> None:
    """YAML root is a list, not a mapping -> None."""
    _write_project_config_yaml(tmp_path, "- one\n- two\n")
    config_path = tmp_path / ".claude" / "project-config.yaml"
    assert _mod.resolve_project_config_auto_merge(config_path) is None


@pytest.mark.parametrize(
    "config_content",
    [
        pytest.param(None, id="absent"),
        pytest.param("pr:\n  auto_merge: true\n", id="explicit-true"),
    ],
)
def test_automerge_allowed_true_when_absent_or_true(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_content: str | None
) -> None:
    monkeypatch.chdir(tmp_path)
    if config_content is not None:
        _write_project_config_yaml(tmp_path, config_content)
    assert _mod.automerge_allowed() is True


def test_automerge_allowed_false_when_config_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_project_config_yaml(tmp_path, "pr:\n  auto_merge: false\n")
    assert _mod.automerge_allowed() is False


def test_resolve_effective_automerge_required_downgrades_when_config_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_project_config_yaml(tmp_path, "pr:\n  auto_merge: false\n")
    assert _mod.resolve_effective_automerge_required(base_required=True) is False


@pytest.mark.parametrize(
    "config_content",
    [
        pytest.param("pr:\n  auto_merge: true\n", id="explicit-true"),
        pytest.param(None, id="absent"),
    ],
)
def test_resolve_effective_automerge_required_stays_true_otherwise(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_content: str | None
) -> None:
    monkeypatch.chdir(tmp_path)
    if config_content is not None:
        _write_project_config_yaml(tmp_path, config_content)
    assert _mod.resolve_effective_automerge_required(base_required=True) is True


def test_resolve_effective_automerge_required_false_base_stays_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_project_config_yaml(tmp_path, "pr:\n  auto_merge: false\n")
    assert _mod.resolve_effective_automerge_required(base_required=False) is False


def test_resolve_effective_monitor_required_downgrades_when_config_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_project_config_yaml(tmp_path, "pr:\n  auto_merge: false\n")
    assert _mod.resolve_effective_monitor_required(base_required=True) is False


@pytest.mark.parametrize(
    "config_content",
    [
        pytest.param("pr:\n  auto_merge: true\n", id="explicit-true"),
        pytest.param(None, id="absent"),
    ],
)
def test_resolve_effective_monitor_required_stays_true_otherwise(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_content: str | None
) -> None:
    monkeypatch.chdir(tmp_path)
    if config_content is not None:
        _write_project_config_yaml(tmp_path, config_content)
    assert _mod.resolve_effective_monitor_required(base_required=True) is True


def test_resolve_effective_monitor_required_false_base_stays_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_project_config_yaml(tmp_path, "pr:\n  auto_merge: false\n")
    assert _mod.resolve_effective_monitor_required(base_required=False) is False


def _run_verify_with_pr(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    state: str,
    auto_merge_request: dict[str, str] | None,
    config_yaml: str | None = None,
    extra_args: tuple[str, ...] = (),
    pr_view_fails: bool = False,
    monitor_state: dict[str, object] | None = None,
) -> tuple[int, dict[str, object]]:
    """Run `verify --require-automerge --json` against a faked `gh pr view`.

    ``extra_args`` are appended to the verify command line; ``pr_view_fails``
    makes `gh pr view` exit non-zero (no PR for the branch); ``monitor_state``
    answers `gh repo view` (``owner/repo``) and review_monitor's ``status
    --json`` with that state.

    Returns (exit_code, parsed JSON payload).
    """
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".git").mkdir()
    if config_yaml is not None:
        _write_project_config_yaml(tmp_path, config_yaml)

    head_sha = "a" * 40

    def _fake_git(*args: str) -> str:
        if args == ("rev-parse", "HEAD"):
            return head_sha
        if args == ("rev-parse", "origin/feature-branch"):
            return head_sha
        return ""

    def _fake_run(
        cmd: list[str], check: bool = False, capture: bool = True
    ) -> subprocess.CompletedProcess[str]:
        if monitor_state is not None and cmd[:3] == ["gh", "repo", "view"]:
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="owner/repo\n", stderr=""
            )
        if monitor_state is not None and str(_mod.MONITOR_SCRIPT) in cmd:
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=json.dumps(monitor_state), stderr=""
            )
        if cmd[:3] == ["gh", "pr", "view"]:
            if pr_view_fails:
                return subprocess.CompletedProcess(
                    args=cmd, returncode=1, stdout="", stderr="no pull requests found"
                )
            payload = {
                "number": 42,
                "url": "https://github.com/example/repo/pull/42",
                "headRefOid": head_sha,
                "state": state,
                "title": "test PR",
                "autoMergeRequest": auto_merge_request,
            }
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=json.dumps(payload), stderr=""
            )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(_mod, "git", _fake_git)
    monkeypatch.setattr(_mod, "run", _fake_run)
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")

    args = _mod.build_parser().parse_args(
        [
            "verify",
            "--branch",
            "feature-branch",
            "--require-automerge",
            *extra_args,
            "--json",
        ]
    )
    exit_code = _mod.cmd_verify(args)

    captured = capsys.readouterr()
    payload: dict[str, object] = json.loads(captured.out)
    return exit_code, payload


def _find_check(payload: dict[str, object], name: str) -> dict[str, object]:
    """Return the check dict named `name` from a verify JSON payload."""
    checks = payload["checks"]
    assert isinstance(checks, list)
    return next(c for c in checks if c["name"] == name)


def test_cmd_verify_downgrades_automerge_when_config_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """End-to-end: pr.auto_merge: false downgrades automerge-enabled to optional
    and the overall verify status stays ok despite auto-merge not being enabled.
    """
    exit_code, payload = _run_verify_with_pr(
        monkeypatch,
        tmp_path,
        capsys,
        state="OPEN",
        auto_merge_request=None,
        config_yaml="pr:\n  auto_merge: false\n",
    )

    assert exit_code == 0
    assert payload["status"] == "ok"
    automerge_check = _find_check(payload, "automerge-enabled")
    assert automerge_check["required"] is False
    warnings = payload["warnings"]
    assert isinstance(warnings, list)
    assert any("pr.auto_merge: false" in w for w in warnings)


# --- monitor-registered downgrade when pr.auto_merge: false (#3548) ---

_MONITOR_WARNING = "monitor-registered check treated as optional"


def _warnings(payload: dict[str, object]) -> list[str]:
    warnings = payload["warnings"]
    assert isinstance(warnings, list)
    return [str(w) for w in warnings]


def test_cmd_verify_downgrades_monitor_when_config_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """pr.auto_merge: false means no monitor is ever registered; the check is
    reported optional and verify stays ok instead of failing finalize Step 4c.
    """
    exit_code, payload = _run_verify_with_pr(
        monkeypatch,
        tmp_path,
        capsys,
        state="OPEN",
        auto_merge_request=None,
        config_yaml="pr:\n  auto_merge: false\n",
        extra_args=("--require-monitor",),
    )

    assert exit_code == 0
    assert payload["status"] == "ok"
    monitor_check = _find_check(payload, "monitor-registered")
    assert monitor_check["required"] is False
    assert monitor_check["passed"] is False
    assert any(_MONITOR_WARNING in w for w in _warnings(payload))


def test_cmd_verify_keeps_monitor_required_when_config_true(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code, payload = _run_verify_with_pr(
        monkeypatch,
        tmp_path,
        capsys,
        state="MERGED",
        auto_merge_request=None,
        config_yaml="pr:\n  auto_merge: true\n",
        extra_args=("--require-monitor",),
    )

    assert exit_code == 1
    assert _find_check(payload, "monitor-registered")["required"] is True
    assert not any(_MONITOR_WARNING in w for w in _warnings(payload))


def test_cmd_verify_keeps_monitor_required_when_config_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code, payload = _run_verify_with_pr(
        monkeypatch,
        tmp_path,
        capsys,
        state="MERGED",
        auto_merge_request=None,
        extra_args=("--require-monitor",),
    )

    assert exit_code == 1
    assert _find_check(payload, "monitor-registered")["required"] is True
    assert not any(_MONITOR_WARNING in w for w in _warnings(payload))


def test_cmd_verify_keeps_monitor_required_on_unparseable_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code, payload = _run_verify_with_pr(
        monkeypatch,
        tmp_path,
        capsys,
        state="MERGED",
        auto_merge_request=None,
        config_yaml=_UNTERMINATED_YAML,
        extra_args=("--require-monitor",),
    )

    assert exit_code == 1
    assert _find_check(payload, "monitor-registered")["required"] is True
    assert not any(_MONITOR_WARNING in w for w in _warnings(payload))


def test_cmd_verify_no_downgrade_warning_without_require_monitor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, payload = _run_verify_with_pr(
        monkeypatch,
        tmp_path,
        capsys,
        state="OPEN",
        auto_merge_request=None,
        config_yaml="pr:\n  auto_merge: false\n",
    )

    assert _find_check(payload, "monitor-registered")["required"] is False
    assert not any(_MONITOR_WARNING in w for w in _warnings(payload))


@pytest.mark.parametrize(
    ("config_yaml", "expected_required"),
    [
        pytest.param("pr:\n  auto_merge: false\n", False, id="config-false"),
        pytest.param("pr:\n  auto_merge: true\n", True, id="config-true"),
    ],
)
def test_cmd_verify_no_pr_skipped_monitor_check_uses_effective_flag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    config_yaml: str,
    expected_required: bool,
) -> None:
    _, payload = _run_verify_with_pr(
        monkeypatch,
        tmp_path,
        capsys,
        state="OPEN",
        auto_merge_request=None,
        config_yaml=config_yaml,
        extra_args=("--require-monitor",),
        pr_view_fails=True,
    )

    monitor_check = _find_check(payload, "monitor-registered")
    assert monitor_check["detail"] == "skipped — no PR"
    assert monitor_check["required"] is expected_required


# --- fail-closed pr.auto_merge gate (#2581) ---

_UNTERMINATED_YAML = "pr:\n  auto_merge: [unterminated\n"
# yaml.safe_load raises a bare ValueError (not a YAMLError) on this date scalar.
_BAD_DATE_YAML = "a: 2001-13-45\n"


def _config_path(root: Path) -> Path:
    return root / ".claude" / "project-config.yaml"


@pytest.mark.parametrize(
    ("content", "expected_reason"),
    [
        pytest.param(_UNTERMINATED_YAML, "invalid YAML in", id="invalid-yaml"),
        pytest.param(_BAD_DATE_YAML, "invalid YAML in", id="bare-value-error"),
        pytest.param("- one\n- two\n", "is not a YAML mapping", id="list-root"),
        pytest.param("pr: [a, b]\n", "is not a mapping", id="list-pr"),
        pytest.param(
            'pr:\n  auto_merge: "false"\n',
            "is not a boolean: 'false'",
            id="string-false",
        ),
        pytest.param("pr:\n  auto_merge:\n", "is not a boolean: None", id="null"),
        pytest.param(
            "pr:\n  auto_merge:true\n", "is not a mapping", id="no-space-true"
        ),
        pytest.param(
            "pr:\n  auto_merge:false\n", "is not a mapping", id="no-space-false"
        ),
        pytest.param(b"pr:\n  auto_merge: \xff\xfe\n", "cannot read", id="bad-utf8"),
    ],
)
def test_read_automerge_gate_refuses_untrustworthy_config(
    tmp_path: Path, content: str | bytes, expected_reason: str
) -> None:
    config_path = _config_path(tmp_path)
    config_path.parent.mkdir(parents=True)
    if isinstance(content, bytes):
        config_path.write_bytes(content)
    else:
        config_path.write_text(content, encoding="utf-8")

    gate = _mod.read_automerge_gate(config_path)

    assert gate.allowed is False
    assert gate.reason is not None
    assert expected_reason in gate.reason
    assert str(config_path) in gate.reason


def test_read_automerge_gate_refuses_directory_at_config_path(tmp_path: Path) -> None:
    config_path = _config_path(tmp_path)
    config_path.mkdir(parents=True)

    gate = _mod.read_automerge_gate(config_path)

    assert gate.allowed is False
    assert gate.reason is not None
    assert gate.reason.startswith("cannot read")


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(None, id="absent"),
        pytest.param("", id="empty"),
        pytest.param("# only a comment\n", id="comment-only"),
        pytest.param("tracking:\n  primary: github\n", id="pr-absent"),
        pytest.param("pr:\n", id="bare-pr"),
        pytest.param("pr:\n  tool: gh\n", id="key-absent"),
        pytest.param("pr:\n  auto_merge: true\n", id="explicit-true"),
    ],
)
def test_read_automerge_gate_allows_missing_or_keyless_config(
    tmp_path: Path, content: str | None
) -> None:
    if content is not None:
        _write_project_config_yaml(tmp_path, content)

    gate = _mod.read_automerge_gate(_config_path(tmp_path))

    assert gate == _mod.AutomergeGate(allowed=True, reason=None)


def test_read_automerge_gate_allows_when_dot_claude_is_a_file(tmp_path: Path) -> None:
    """A regular file where `.claude/` should be is NotADirectoryError: no config."""
    (tmp_path / ".claude").write_text("not a directory\n", encoding="utf-8")

    gate = _mod.read_automerge_gate(_config_path(tmp_path))

    assert gate == _mod.AutomergeGate(allowed=True, reason=None)


def test_read_automerge_gate_explicit_false_is_not_a_refusal(tmp_path: Path) -> None:
    _write_project_config_yaml(tmp_path, "pr:\n  auto_merge: false\n")

    gate = _mod.read_automerge_gate(_config_path(tmp_path))

    assert gate == _mod.AutomergeGate(allowed=False, reason=None)


def test_automerge_allowed_is_fail_closed_wrapper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    assert _mod.automerge_allowed() is True

    _write_project_config_yaml(tmp_path, _UNTERMINATED_YAML)
    assert _mod.automerge_allowed() is False


# expected: True / False is an AutomergeGate(<bool>, None) verdict; None is a
# refusal carrying the no-PyYAML reason.
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param(
            "pr:\n  tool: gh\n  auto_create: false\n", True, id="repo-shaped-no-token"
        ),
        pytest.param("", True, id="empty"),
        pytest.param("# only a comment\n", True, id="comment-only"),
        pytest.param("pr:\n  # auto_merge: false\n", True, id="commented-out-token"),
        pytest.param("pr:\n  auto_merge: true\n", True, id="true"),
        pytest.param("pr:\n  auto_merge: True\n", True, id="True"),
        pytest.param("pr:\n  auto_merge: TRUE\n", True, id="TRUE"),
        pytest.param("pr:\n  auto_merge: true  # note\n", True, id="true-comment"),
        pytest.param(
            "pr:\n  tool: gh\n  auto_merge: true\n", True, id="true-after-sibling"
        ),
        pytest.param("pr:\n  auto_merge: false\n", False, id="false"),
        pytest.param("pr:\n  auto_merge: False\n", False, id="False"),
        pytest.param("pr:\n  auto_merge: FALSE\n", False, id="FALSE"),
        pytest.param("pr:   # c\n  auto_merge: false\n", False, id="pr-header-comment"),
        pytest.param("pr: {auto_merge: false}\n", None, id="flow-style"),
        pytest.param("pr:\n  auto_merge: yes\n", None, id="yes"),
        pytest.param("pr:\n  auto_merge: no\n", None, id="no"),
        pytest.param('pr:\n  auto_merge: "false"\n', None, id="quoted"),
        pytest.param("pr:\n  auto_merge: true#x\n", None, id="true-hash-no-space"),
        pytest.param("pr:\n  auto_merge:true\n", None, id="true-no-space"),
        pytest.param("pr:\n  auto_merge:false\n", None, id="false-no-space"),
        pytest.param(
            "pr:\n  auto_merge: false\n  auto_merge: true\n", None, id="doubled-token"
        ),
        pytest.param("other:\n  auto_merge: false\n", None, id="outside-pr"),
        pytest.param("pr:\n  sub:\n    auto_merge: false\n", None, id="nested-deeper"),
        pytest.param(
            "pr:\n  notes: |\n    set auto_merge: false later\n",
            None,
            id="block-scalar-mention",
        ),
        pytest.param("pr: {\n  auto_merge: false\n}\n", None, id="multiline-flow"),
        pytest.param("  auto_merge: false\n", None, id="indented-without-parent"),
        pytest.param("pr:\n\tauto_merge: false\n", None, id="tab-indent"),
    ],
)
def test_read_automerge_gate_without_pyyaml(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    content: str,
    expected: bool | None,
) -> None:
    monkeypatch.setattr(_mod, "yaml", None)
    _write_project_config_yaml(tmp_path, content)

    gate = _mod.read_automerge_gate(_config_path(tmp_path))

    if expected is None:
        assert gate == _mod.AutomergeGate(allowed=False, reason=_NO_YAML_REASON)
    else:
        assert gate == _mod.AutomergeGate(allowed=expected, reason=None)


def test_read_automerge_gate_without_pyyaml_allows_missing_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(_mod, "yaml", None)

    gate = _mod.read_automerge_gate(_config_path(tmp_path))

    assert gate == _mod.AutomergeGate(allowed=True, reason=None)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(_UNTERMINATED_YAML, id="invalid-yaml"),
        pytest.param('pr:\n  auto_merge: "false"\n', id="string-false"),
        pytest.param(None, id="directory"),
    ],
)
def test_resolve_effective_automerge_required_ignores_fail_closed_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str | None
) -> None:
    """verify must never downgrade --require-automerge on an unreadable config."""
    monkeypatch.chdir(tmp_path)
    if content is None:
        _config_path(tmp_path).mkdir(parents=True)
    else:
        _write_project_config_yaml(tmp_path, content)

    assert _mod.automerge_allowed() is False
    assert _mod.resolve_effective_automerge_required(base_required=True) is True


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(_UNTERMINATED_YAML, id="invalid-yaml"),
        pytest.param('pr:\n  auto_merge: "false"\n', id="string-false"),
        pytest.param(None, id="directory"),
    ],
)
def test_resolve_effective_monitor_required_ignores_fail_closed_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str | None
) -> None:
    """verify must never downgrade --require-monitor on an unreadable config."""
    monkeypatch.chdir(tmp_path)
    if content is None:
        _config_path(tmp_path).mkdir(parents=True)
    else:
        _write_project_config_yaml(tmp_path, content)

    assert _mod.automerge_allowed() is False
    assert _mod.resolve_effective_monitor_required(base_required=True) is True


def test_cmd_verify_keeps_automerge_required_on_unparseable_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code, payload = _run_verify_with_pr(
        monkeypatch,
        tmp_path,
        capsys,
        state="OPEN",
        auto_merge_request=None,
        config_yaml=_UNTERMINATED_YAML,
    )

    assert exit_code == 1
    assert _find_check(payload, "automerge-enabled")["required"] is True


# --- MERGED PR accepted by --require-automerge (#2163) ---


def test_check_automerge_passes_when_pr_already_merged() -> None:
    summary = _mod.ShipSummary(pr_state="MERGED")

    result = _mod.check_automerge(summary, required=True)

    assert result.passed is True
    assert result.name == "automerge-enabled"
    assert result.required is True
    assert "merged" in result.detail.lower()
    assert summary.automerge_enabled is False


def test_check_automerge_fails_when_pr_closed_unmerged() -> None:
    summary = _mod.ShipSummary(pr_state="CLOSED")

    result = _mod.check_automerge(summary, required=True)

    assert result.passed is False
    assert result.detail == "auto-merge is not enabled on the PR"


def test_check_automerge_fails_when_pr_open_and_not_armed() -> None:
    summary = _mod.ShipSummary(pr_state="OPEN")

    result = _mod.check_automerge(summary, required=True)

    assert result.passed is False


@pytest.mark.parametrize(
    ("pr_state", "method", "expected_detail"),
    [
        pytest.param("OPEN", "SQUASH", "SQUASH", id="open-armed-method"),
        pytest.param("OPEN", "", "enabled", id="open-armed-no-method"),
        pytest.param("MERGED", "SQUASH", "SQUASH", id="merged-armed-wins"),
    ],
)
def test_check_automerge_armed_path_unchanged(
    pr_state: str, method: str, expected_detail: str
) -> None:
    summary = _mod.ShipSummary(
        pr_state=pr_state, automerge_enabled=True, automerge_method=method
    )

    result = _mod.check_automerge(summary, required=True)

    assert result.passed is True
    assert result.detail == expected_detail


def test_cmd_verify_require_automerge_accepts_merged_pr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code, payload = _run_verify_with_pr(
        monkeypatch, tmp_path, capsys, state="MERGED", auto_merge_request=None
    )

    assert exit_code == 0
    assert payload["status"] == "ok"
    assert payload["pr_state"] == "MERGED"
    assert payload["automerge_enabled"] is False
    automerge_check = _find_check(payload, "automerge-enabled")
    assert automerge_check["passed"] is True
    assert automerge_check["required"] is True
    detail = automerge_check["detail"]
    assert isinstance(detail, str)
    assert "merged" in detail.lower()


def test_cmd_verify_require_automerge_fails_closed_unmerged_pr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code, payload = _run_verify_with_pr(
        monkeypatch, tmp_path, capsys, state="CLOSED", auto_merge_request=None
    )

    assert exit_code == 1
    assert payload["status"] == "failed"
    assert payload["pr_state"] == "CLOSED"
    automerge_check = _find_check(payload, "automerge-enabled")
    assert automerge_check["passed"] is False
    assert automerge_check["required"] is True


def test_cmd_verify_require_automerge_armed_open_pr_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code, payload = _run_verify_with_pr(
        monkeypatch,
        tmp_path,
        capsys,
        state="OPEN",
        auto_merge_request={"mergeMethod": "SQUASH"},
    )

    assert exit_code == 0
    assert payload["status"] == "ok"
    assert payload["automerge_enabled"] is True
    assert payload["automerge_method"] == "SQUASH"
    assert _find_check(payload, "automerge-enabled")["detail"] == "SQUASH"


@pytest.mark.parametrize(
    ("pr_state", "armed", "expected"),
    [
        pytest.param("OPEN", True, "enabled (SQUASH)", id="open-armed"),
        pytest.param("MERGED", True, "enabled (SQUASH)", id="merged-armed"),
        pytest.param("MERGED", False, "n/a (PR already merged)", id="merged-unarmed"),
        pytest.param("OPEN", False, "disabled", id="open-unarmed"),
        pytest.param("CLOSED", False, "disabled", id="closed-unarmed"),
    ],
)
def test_render_markdown_auto_merge_line(
    pr_state: str, armed: bool, expected: str
) -> None:
    summary = _mod.ShipSummary(
        pr_state=pr_state,
        automerge_enabled=armed,
        automerge_method="SQUASH" if armed else "",
    )

    rendered = _mod.render_markdown(summary)

    line = next(
        ln for ln in rendered.splitlines() if ln.startswith("- **Auto-merge:**")
    )
    assert line == f"- **Auto-merge:** {expected}"


def test_cmd_check_automerge_allowed_prints_true_and_exits_0_when_config_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    exit_code = _mod.main(["check-automerge-allowed"])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert captured.out == "true\n"


def test_cmd_check_automerge_allowed_prints_false_and_exits_1_when_config_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_project_config_yaml(tmp_path, "pr:\n  auto_merge: false\n")
    exit_code = _mod.main(["check-automerge-allowed"])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert captured.out == "false\n"


def test_cmd_check_automerge_allowed_reads_requested_repo_path(
    arm_repo: Path,
    make_git_repo: Callable[..., Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    allowed_repo = make_git_repo("allowed")
    blocked_repo = arm_repo
    _write_project_config_yaml(allowed_repo, "pr:\n  auto_merge: true\n")
    _write_project_config_yaml(blocked_repo, "pr:\n  auto_merge: false\n")

    args = _mod.build_parser().parse_args(
        ["check-automerge-allowed", "--repo-path", str(blocked_repo)]
    )
    assert _mod.cmd_check_automerge_allowed(args) == 1
    assert capsys.readouterr().out == "false\n"

    args = _mod.build_parser().parse_args(
        ["check-automerge-allowed", "--repo-path", str(allowed_repo)]
    )
    assert _mod.cmd_check_automerge_allowed(args) == 0
    assert capsys.readouterr().out == "true\n"


def test_cmd_check_automerge_allowed_reads_repo_path_outside_cwd(
    tmp_path: Path, arm_repo: Path
) -> None:
    repo = arm_repo
    outside_repo = tmp_path / "outside"
    outside_repo.mkdir()
    _write_project_config_yaml(repo, "pr:\n  auto_merge: false\n")

    result = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "check-automerge-allowed",
            "--repo-path",
            str(repo),
        ],
        cwd=outside_repo,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert result.stdout == "false\n"


def test_check_automerge_allowed_refuses_when_pyyaml_unavailable_and_shape_unreadable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_project_config_yaml(tmp_path, "pr: {auto_merge: false}\n")
    monkeypatch.setattr(_mod, "yaml", None)

    exit_code = _mod.main(["check-automerge-allowed"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert captured.out == "false\n"
    assert captured.err == _undeterminable_stderr(_NO_YAML_REASON)


def test_cmd_check_automerge_allowed_without_pyyaml_reads_canonical_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_project_config_yaml(tmp_path, "pr:\n  auto_merge: false\n")
    monkeypatch.setattr(_mod, "yaml", None)

    exit_code = _mod.main(["check-automerge-allowed"])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert captured.out == "false\n"
    assert captured.err == "pr.auto_merge: false declared in worktree config\n"


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(_UNTERMINATED_YAML, id="invalid-yaml"),
        pytest.param(_BAD_DATE_YAML, id="bare-value-error"),
    ],
)
def test_cmd_check_automerge_allowed_exits_2_on_unparseable_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    content: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_project_config_yaml(tmp_path, content)

    exit_code = _mod.main(["check-automerge-allowed"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert captured.out == "false\n"
    assert captured.err.startswith(
        "ERROR: cannot determine pr.auto_merge (invalid YAML in "
    )
    assert captured.err.endswith("(fail closed, #2046/#2581)\n")


def test_cmd_check_automerge_allowed_repo_path_subdirectory_finds_root_config(
    arm_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_project_config_yaml(arm_repo, "pr:\n  auto_merge: false\n")
    sub = arm_repo / "a" / "b"
    sub.mkdir(parents=True)

    exit_code = _mod.main(["check-automerge-allowed", "--repo-path", str(sub)])

    assert exit_code == 1
    assert capsys.readouterr().out == "false\n"


@pytest.mark.parametrize(
    ("name", "make_dir", "message"),
    [
        pytest.param(
            "plain", True, "--repo-path is not inside a git work tree", id="non-repo"
        ),
        pytest.param("missing", False, "--repo-path is not a directory", id="missing"),
    ],
)
def test_cmd_check_automerge_allowed_rejects_non_repo_and_missing_repo_path(
    arm_repo: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
    make_dir: bool,
    message: str,
) -> None:
    """`arm_repo` is requested only for its GIT_* env strip."""
    target = tmp_path / name
    if make_dir:
        target.mkdir()

    exit_code = _mod.main(["check-automerge-allowed", "--repo-path", str(target)])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert captured.out == ""
    assert captured.err == f"ERROR: {message}: {target}\n"


# --- module-load fallback + config_path fix (#2373) ---


def test_resolve_project_config_auto_merge_module_unavailable_and_config_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Shared cw.project_config module unavailable -> read config_path directly."""
    monkeypatch.setattr(_mod, "_project_config", None)
    monkeypatch.setattr(_mod, "_load_project_config_module", lambda: None)
    _write_project_config_yaml(tmp_path, "pr:\n  auto_merge: false\n")
    config_path = tmp_path / ".claude" / "project-config.yaml"
    assert _mod.resolve_project_config_auto_merge(config_path) is False


def test_automerge_allowed_false_when_module_unavailable_and_config_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(_mod, "_project_config", None)
    monkeypatch.setattr(_mod, "_load_project_config_module", lambda: None)
    monkeypatch.chdir(tmp_path)
    _write_project_config_yaml(tmp_path, "pr:\n  auto_merge: false\n")
    assert _mod.automerge_allowed() is False


def test_resolve_project_config_auto_merge_module_unavailable_and_config_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Shared module unavailable and no config file present -> None, no crash."""
    monkeypatch.setattr(_mod, "_project_config", None)
    monkeypatch.setattr(_mod, "_load_project_config_module", lambda: None)
    config_path = tmp_path / ".claude" / "project-config.yaml"
    assert _mod.resolve_project_config_auto_merge(config_path) is None


def test_resolve_project_config_auto_merge_module_unavailable_malformed_yaml(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Shared module unavailable and malformed YAML -> None, no exception."""
    monkeypatch.setattr(_mod, "_project_config", None)
    monkeypatch.setattr(_mod, "_load_project_config_module", lambda: None)
    _write_project_config_yaml(tmp_path, "pr:\n  auto_merge: [false\n  unterminated")
    config_path = tmp_path / ".claude" / "project-config.yaml"
    assert _mod.resolve_project_config_auto_merge(config_path) is None


def test_resolve_project_config_auto_merge_reads_exactly_config_path_when_shape_differs(
    tmp_path: Path,
) -> None:
    """config_path need not sit two levels under a `.claude` dir for the read
    to work — the previous config_path.parent.parent guess silently missed
    this shape and returned None instead of the actual False.
    """
    config_dir = tmp_path / "not-dot-claude"
    config_dir.mkdir(parents=True)
    config_path = config_dir / "project-config.yaml"
    config_path.write_text("pr:\n  auto_merge: false\n", encoding="utf-8")
    assert _mod.resolve_project_config_auto_merge(config_path) is False


def test_resolve_project_config_auto_merge_pyyaml_unavailable_shape_differs_no_crash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The `yaml is None` guard must stay first in the fallback body — without
    it, the direct-read branch would call `yaml.safe_load` on `None` and
    raise AttributeError instead of degrading to None.
    """
    config_dir = tmp_path / "not-dot-claude"
    config_dir.mkdir(parents=True)
    config_path = config_dir / "project-config.yaml"
    config_path.write_text("pr:\n  auto_merge: false\n", encoding="utf-8")
    monkeypatch.setattr(_mod, "yaml", None)
    assert _mod.resolve_project_config_auto_merge(config_path) is None


def test_pr_state_merged_matches_cw_gh_constant() -> None:
    """The script keeps its own MERGED literal; pin it to the cw.gh source."""
    from cw.gh import _GH_PR_STATE_MERGED

    assert _mod.PR_STATE_MERGED == _GH_PR_STATE_MERGED


def test_script_runs_without_cw_importable() -> None:
    """The script is exec'd via its shebang interpreter, where `cw` is absent.

    `-S` skips site processing (so the editable `.pth` does not expose `cw`)
    on the SAME interpreter, keeping compiled deps loadable.
    """
    result = subprocess.run(
        [sys.executable, "-S", str(_SCRIPT), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "verify" in result.stdout


# --- arm-automerge: bounded retry + read-back (#2576) ---

_ARM_PR = "42"
_SHA = "0123456789abcdef0123456789abcdef01234567"
_VIEW = ["pr", "view", _ARM_PR, "--json", "state,autoMergeRequest"]
_MERGE = ["pr", "merge", _ARM_PR, "--auto", "--squash", "--match-head-commit", _SHA]
_ARM_VIEW_MERGED = '{"state":"MERGED","autoMergeRequest":null}'
_GRAPHQL_ERROR = "GraphQL: Pull request is not mergeable (enablePullRequestAutoMerge)"
# NOT a captured gh message: no observed `--match-head-commit` mismatch output was
# available, so this stand-in only pins that gh's stderr passes through verbatim.
_HEAD_MOVED_STDERR = "stand-in: PR head does not match the --match-head-commit SHA"
_SEAM_DISALLOWED_DETAIL = (
    "pr.auto_merge: false in .claude/project-config.yaml (#2046) -- no gh call made"
)
_NO_YAML_REASON = "PyYAML unavailable and pr.auto_merge could not be read without it"


def _undeterminable_stderr(reason: str) -> str:
    return (
        f"ERROR: cannot determine pr.auto_merge ({reason}); "
        "refusing to arm auto-merge (fail closed, #2046/#2581)\n"
    )


def _python(no_site: bool) -> list[str]:
    """The interpreter argv; ``-S`` hides site-packages (and so PyYAML)."""
    return [sys.executable, "-S"] if no_site else [sys.executable]


@pytest.fixture
def arm_repo(
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """A real git repo, with every inherited ``GIT_*`` var removed.

    The script runs ``git -C <path> rev-parse --show-toplevel`` with the
    inherited env, so a ``GIT_DIR`` from a wrapping git hook would redirect it.
    The suite-wide ``GIT_CEILING_DIRECTORIES`` (``tests/_git_ceiling.py``) still
    stops repo discovery at the basetemp, so a plain ``tmp_path`` subdirectory
    is "not in a work tree" even when a TMPDIR sits under a worktree.
    """
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
    return make_git_repo("repo")


def _run_arm(
    repo: Path,
    fake_bin: Path,
    *extra: str,
    head_sha: str | None = _SHA,
    no_site: bool = False,
) -> subprocess.CompletedProcess[str]:
    sha_args = ["--head-sha", head_sha] if head_sha is not None else []
    return subprocess.run(
        [
            *_python(no_site),
            str(_SCRIPT),
            "arm-automerge",
            _ARM_PR,
            "--backoff-seconds",
            "0",
            "--repo-path",
            str(repo),
            *sha_args,
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **shim_env(fake_bin)},
    )


def _run_check_allowed(
    repo_path: Path, *, no_site: bool = False
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            *_python(no_site),
            str(_SCRIPT),
            "check-automerge-allowed",
            "--repo-path",
            str(repo_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _merge_calls(fake_bin: Path) -> list[list[str]]:
    return [call for call in gh_calls(fake_bin) if call[:2] == ["pr", "merge"]]


def _merge_count(fake_bin: Path) -> int:
    return len(_merge_calls(fake_bin))


def test_arm_automerge_transient_error_then_success(
    tmp_path: Path, arm_repo: Path
) -> None:
    """Ticket repro: first merge fails with a GraphQL error, the retry arms it."""
    fake_bin = stub_gh_arm(
        tmp_path, [(1, _GRAPHQL_ERROR, None), (0, "", ARM_VIEW_ARMED)]
    )

    result = _run_arm(arm_repo, fake_bin)

    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["status"] == "armed"
    assert out["attempts"] == 2
    assert out["pr_number"] == int(_ARM_PR)
    # pre-read, merge 1 (fails), post-read, [sleep], pre-read, merge 2, post-read
    assert_gh_calls(fake_bin, [_VIEW, _MERGE, _VIEW, _VIEW, _MERGE, _VIEW])


def test_arm_automerge_already_armed_is_noop_success(
    tmp_path: Path, arm_repo: Path
) -> None:
    """The pin applies only to arms this call issues: no merge, so no pin."""
    fake_bin = stub_gh_arm(tmp_path, [(0, "", None)], initial_view=ARM_VIEW_ARMED)

    result = _run_arm(arm_repo, fake_bin)

    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["status"] == "armed"
    assert out["attempts"] == 0
    assert_gh_calls(fake_bin, [_VIEW])
    assert _merge_count(fake_bin) == 0


def test_arm_automerge_exit_zero_null_readback_then_armed(
    tmp_path: Path, arm_repo: Path
) -> None:
    """#1140 shape: gh exits 0 without arming; the read-back drives the retry."""
    fake_bin = stub_gh_arm(tmp_path, [(0, "", None), (0, "", ARM_VIEW_ARMED)])

    result = _run_arm(arm_repo, fake_bin)

    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["status"] == "armed"
    assert out["attempts"] == 2
    assert _merge_count(fake_bin) == 2


def test_arm_automerge_persistent_failure_carries_gh_stderr(
    tmp_path: Path, arm_repo: Path
) -> None:
    fake_bin = stub_gh_arm(tmp_path, [(1, _GRAPHQL_ERROR, None)])

    result = _run_arm(arm_repo, fake_bin)

    assert result.returncode == 1
    out = json.loads(result.stdout)
    assert out["status"] == "failed"
    assert out["attempts"] == out["max_attempts"] == _mod.ARM_MAX_ATTEMPTS
    assert out["gh_exit_code"] == 1
    assert out["gh_stderr"] == _GRAPHQL_ERROR
    assert (
        f"ERROR: gh pr merge --auto failed after 4/4 attempts (exit 1): "
        f"{_GRAPHQL_ERROR}" in result.stderr
    )
    assert _merge_count(fake_bin) == _mod.ARM_MAX_ATTEMPTS


def test_arm_automerge_persistent_exit_zero_null_readback_fails(
    tmp_path: Path, arm_repo: Path
) -> None:
    fake_bin = stub_gh_arm(tmp_path, [(0, "", None)])

    result = _run_arm(arm_repo, fake_bin, "--attempts", "2")

    assert result.returncode == 1
    out = json.loads(result.stdout)
    assert out["status"] == "failed"
    assert out["gh_exit_code"] == 0
    assert out["gh_stderr"] == ""
    assert "autoMergeRequest read back null (#1140)" in out["detail"]
    assert _merge_count(fake_bin) == 2


def test_arm_automerge_already_queued_nonzero_exit_counts_as_armed(
    tmp_path: Path, arm_repo: Path
) -> None:
    """gh exits 1 ("already queued") but the read-back shows it armed."""
    fake_bin = stub_gh_arm(
        tmp_path, [(1, "Pull request is already queued", ARM_VIEW_ARMED)]
    )

    result = _run_arm(arm_repo, fake_bin)

    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["status"] == "armed"
    assert out["attempts"] == 1
    assert_gh_calls(fake_bin, [_VIEW, _MERGE, _VIEW])


def test_arm_automerge_merged_readback_is_success(
    tmp_path: Path, arm_repo: Path
) -> None:
    fake_bin = stub_gh_arm(tmp_path, [(0, "", _ARM_VIEW_MERGED)])

    result = _run_arm(arm_repo, fake_bin)

    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["status"] == "merged"
    assert out["pr_state"] == "MERGED"
    assert out["attempts"] == 1


def test_arm_automerge_refused_by_seam_makes_zero_gh_calls(
    tmp_path: Path, arm_repo: Path
) -> None:
    """#2046: pr.auto_merge: false must never reach `gh pr merge --auto`."""
    _write_project_config_yaml(arm_repo, "pr:\n  auto_merge: false\n")
    fake_bin = stub_gh_arm(tmp_path, [(0, "", ARM_VIEW_ARMED)])

    result = _run_arm(arm_repo, fake_bin)

    assert result.returncode == _mod.EXIT_ARM_DISALLOWED == 3
    assert json.loads(result.stdout) == {
        "status": "skipped",
        "pr_number": int(_ARM_PR),
        "attempts": 0,
        "max_attempts": _mod.ARM_MAX_ATTEMPTS,
        "pr_state": "",
        "gh_exit_code": None,
        "gh_stderr": "",
        "detail": _SEAM_DISALLOWED_DETAIL,
    }
    assert gh_calls(fake_bin) == []


def test_arm_automerge_zero_attempts_is_invocation_error(
    tmp_path: Path, arm_repo: Path
) -> None:
    fake_bin = stub_gh_arm(tmp_path, [(0, "", ARM_VIEW_ARMED)])

    result = _run_arm(arm_repo, fake_bin, "--attempts", "0")

    assert result.returncode == 2
    assert "--attempts must be >= 1" in result.stderr
    assert gh_calls(fake_bin) == []


def test_arm_automerge_unknown_subcommand_from_stale_copy_exits_two() -> None:
    """A stale script copy lacking the subcommand fails in argparse with exit 2."""
    result = subprocess.run(
        [sys.executable, str(_SCRIPT), "no-such-subcommand", _ARM_PR],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(_UNTERMINATED_YAML, id="invalid-yaml"),
        pytest.param(_BAD_DATE_YAML, id="bare-value-error"),
    ],
)
def test_cmd_arm_automerge_undeterminable_config_refuses_before_any_gh_call(
    tmp_path: Path, arm_repo: Path, content: str
) -> None:
    _write_project_config_yaml(arm_repo, content)
    fake_bin = stub_gh_arm(tmp_path, [(0, "", ARM_VIEW_ARMED)])
    config_path = _config_path(arm_repo.resolve())

    result = _run_arm(arm_repo, fake_bin)

    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == _undeterminable_stderr(f"invalid YAML in {config_path}")
    assert gh_calls(fake_bin) == []


# --- arm-automerge without PyYAML, end to end under `python -S` (#2581) ---

_DOUBLED_KEY_YAML = "pr:\n  auto_merge: false\n  auto_merge: true\n"
# (id, config or None for no file, check-automerge-allowed exit, arm-automerge exit)
_NO_YAML_CASES = [
    ("no-config", None, 0, 0),
    ("repo-shaped-no-token", "pr:\n  tool: gh\n  auto_create: false\n", 0, 0),
    ("canonical-true", "pr:\n  auto_merge: true\n", 0, 0),
    ("canonical-false", "pr:\n  auto_merge: false\n", 1, 3),
    ("flow-style", "pr: {auto_merge: false}\n", 2, 2),
    ("yes", "pr:\n  auto_merge: yes\n", 2, 2),
    ("no", "pr:\n  auto_merge: no\n", 2, 2),
    ("doubled-token", _DOUBLED_KEY_YAML, 2, 2),
]
_NO_YAML_PARAMS = [
    pytest.param(config, check_exit, arm_exit, id=case_id)
    for case_id, config, check_exit, arm_exit in _NO_YAML_CASES
]


def test_dash_s_interpreter_cannot_import_pyyaml() -> None:
    """Sanity: `-S` must hide PyYAML, or the tests below prove nothing."""
    result = subprocess.run(
        [sys.executable, "-S", "-c", "import yaml"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "No module named 'yaml'" in result.stderr


@pytest.mark.parametrize(("config", "check_exit", "arm_exit"), _NO_YAML_PARAMS)
def test_check_automerge_allowed_without_pyyaml_subprocess(
    arm_repo: Path, config: str | None, check_exit: int, arm_exit: int
) -> None:
    del arm_exit  # the arm-automerge half of the shared table
    if config is not None:
        _write_project_config_yaml(arm_repo, config)

    result = _run_check_allowed(arm_repo, no_site=True)

    assert result.returncode == check_exit, result.stderr
    if check_exit == 0:
        assert (result.stdout, result.stderr) == ("true\n", "")
    elif check_exit == 1:
        assert result.stdout == "false\n"
        assert result.stderr == "pr.auto_merge: false declared in worktree config\n"
    else:
        assert result.stdout == "false\n"
        assert result.stderr == _undeterminable_stderr(_NO_YAML_REASON)


@pytest.mark.parametrize(("config", "check_exit", "arm_exit"), _NO_YAML_PARAMS)
def test_arm_automerge_without_pyyaml_subprocess(
    tmp_path: Path,
    arm_repo: Path,
    config: str | None,
    check_exit: int,
    arm_exit: int,
) -> None:
    del check_exit  # the check-automerge-allowed half of the shared table
    if config is not None:
        _write_project_config_yaml(arm_repo, config)
    fake_bin = stub_gh_arm(tmp_path, [(0, "", ARM_VIEW_ARMED)])

    result = _run_arm(arm_repo, fake_bin, no_site=True)

    assert result.returncode == arm_exit, result.stderr
    if arm_exit == 0:
        assert result.stderr == ""
        assert json.loads(result.stdout)["status"] == "armed"
        assert_gh_calls(fake_bin, [_VIEW, _MERGE, _VIEW])
    elif arm_exit == _mod.EXIT_ARM_DISALLOWED:
        assert json.loads(result.stdout)["status"] == "skipped"
        assert gh_calls(fake_bin) == []
    else:
        assert result.stdout == ""
        assert result.stderr == _undeterminable_stderr(_NO_YAML_REASON)
        assert gh_calls(fake_bin) == []


def test_checked_in_project_config_is_allowed_without_pyyaml(
    tmp_path: Path, arm_repo: Path
) -> None:
    """This repo's own config never mentions auto_merge: allowed without PyYAML."""
    checked_in = _REPO_ROOT / ".claude" / "project-config.yaml"
    _write_project_config_yaml(arm_repo, checked_in.read_text(encoding="utf-8"))
    fake_bin = stub_gh_arm(tmp_path, [(0, "", ARM_VIEW_ARMED)])

    check = _run_check_allowed(arm_repo, no_site=True)
    arm = _run_arm(arm_repo, fake_bin, no_site=True)

    assert (check.returncode, check.stdout, check.stderr) == (0, "true\n", "")
    assert (arm.returncode, arm.stderr) == (0, "")
    assert json.loads(arm.stdout)["status"] == "armed"
    assert_gh_calls(fake_bin, [_VIEW, _MERGE, _VIEW])


# --- arm-automerge head pin (#2581) ---


def test_arm_automerge_head_mismatch_fails_loudly_with_gh_stderr(
    tmp_path: Path, arm_repo: Path
) -> None:
    fake_bin = stub_gh_arm(tmp_path, [(1, _HEAD_MOVED_STDERR, None)])

    result = _run_arm(arm_repo, fake_bin)

    assert result.returncode == 1
    out = json.loads(result.stdout)
    assert out["status"] == "failed"
    assert out["gh_stderr"] == _HEAD_MOVED_STDERR
    assert _HEAD_MOVED_STDERR in result.stderr
    assert _merge_calls(fake_bin) == [_MERGE] * _mod.ARM_MAX_ATTEMPTS


def test_arm_automerge_requires_head_sha(tmp_path: Path, arm_repo: Path) -> None:
    fake_bin = stub_gh_arm(tmp_path, [(0, "", ARM_VIEW_ARMED)])

    result = _run_arm(arm_repo, fake_bin, head_sha=None)

    assert result.returncode == 2
    assert "--head-sha" in result.stderr
    assert gh_calls(fake_bin) == []


def test_arm_automerge_rejects_malformed_head_sha_subprocess(
    tmp_path: Path, arm_repo: Path
) -> None:
    fake_bin = stub_gh_arm(tmp_path, [(0, "", ARM_VIEW_ARMED)])

    result = _run_arm(arm_repo, fake_bin, head_sha="abc123")

    assert result.returncode == 2
    assert "expected a full 40-character hex commit SHA, got 'abc123'" in (
        result.stderr
    )
    assert gh_calls(fake_bin) == []


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("", id="empty"),
        pytest.param("abc123", id="abbreviated"),
        pytest.param("main", id="branch-name"),
        pytest.param("a" * 39, id="39-hex"),
        pytest.param("a" * 41, id="41-hex"),
        pytest.param("g" * 40, id="40-non-hex"),
    ],
)
def test_arm_automerge_rejects_malformed_head_sha(value: str) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _mod.build_parser().parse_args(["arm-automerge", _ARM_PR, "--head-sha", value])

    assert excinfo.value.code == 2


def test_arm_automerge_head_sha_accepts_uppercase_and_lowercases() -> None:
    args = _mod.build_parser().parse_args(
        ["arm-automerge", _ARM_PR, "--head-sha", _SHA.upper()]
    )

    assert args.head_sha == _SHA


# --- arm-automerge --repo-path normalization (#2581) ---


def test_git_toplevel_resolves_subdirectory_and_rejects_non_repo(
    tmp_path: Path, arm_repo: Path
) -> None:
    sub = arm_repo / "a" / "b"
    sub.mkdir(parents=True)
    plain = tmp_path / "plain"
    plain.mkdir()

    assert _mod._git_toplevel(sub) == arm_repo.resolve()
    assert _mod._git_toplevel(plain) is None


def test_arm_automerge_subdirectory_repo_path_reads_root_config(
    tmp_path: Path, arm_repo: Path
) -> None:
    _write_project_config_yaml(arm_repo, "pr:\n  auto_merge: false\n")
    sub = arm_repo / "a" / "b"
    sub.mkdir(parents=True)
    fake_bin = stub_gh_arm(tmp_path, [(0, "", ARM_VIEW_ARMED)])

    result = _run_arm(sub, fake_bin)

    assert result.returncode == _mod.EXIT_ARM_DISALLOWED, result.stderr
    assert gh_calls(fake_bin) == []


def test_arm_automerge_repo_path_not_in_git_work_tree_is_invocation_error(
    tmp_path: Path, arm_repo: Path
) -> None:
    """`arm_repo` is requested only for its GIT_* env strip."""
    plain = tmp_path / "plain"
    plain.mkdir()
    fake_bin = stub_gh_arm(tmp_path, [(0, "", ARM_VIEW_ARMED)])

    result = _run_arm(plain, fake_bin)

    assert result.returncode == 2
    assert result.stdout == ""
    assert f"ERROR: --repo-path is not inside a git work tree: {plain}" in (
        result.stderr
    )
    assert gh_calls(fake_bin) == []


# --- arm-automerge in-process (monkeypatched run, injected sleep) ---


def _cp(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _patch_run(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[list[str]], subprocess.CompletedProcess[str]],
    cwds: list[Path | None] | None = None,
) -> list[list[str]]:
    """Patch ``run``; ``cwds``, when given, receives each call's ``cwd`` in order."""
    calls: list[list[str]] = []

    def _fake_run(
        cmd: list[str],
        check: bool = False,
        capture: bool = True,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if cwds is not None:
            cwds.append(cwd)
        return handler(cmd)

    monkeypatch.setattr(_mod, "run", _fake_run)
    return calls


def _always_failing_gh(
    merge: subprocess.CompletedProcess[str],
) -> Callable[[list[str]], subprocess.CompletedProcess[str]]:
    def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "merge"]:
            return merge
        return _cp(stdout=ARM_VIEW_OPEN)

    return _handler


def _with_toplevel(
    root: Path,
    inner: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> Callable[[list[str]], subprocess.CompletedProcess[str]]:
    """Answer ``git -C <p> rev-parse --show-toplevel`` with ``root``; else ``inner``."""

    def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "-C"] and cmd[3:] == ["rev-parse", "--show-toplevel"]:
            return _cp(stdout=f"{root}\n")
        return inner(cmd)

    return _handler


def test_arm_automerge_pins_merge_to_head_sha_in_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_run(monkeypatch, _always_failing_gh(_cp(returncode=1)))

    _mod.arm_automerge(
        42, head_sha=_SHA, attempts=2, backoff_seconds=0.0, sleep=lambda _s: None
    )

    merges = [c for c in calls if c[:3] == ["gh", "pr", "merge"]]
    assert (
        merges
        == [
            [
                "gh",
                "pr",
                "merge",
                "42",
                "--auto",
                "--squash",
                "--match-head-commit",
                _SHA,
            ]
        ]
        * 2
    )


def test_arm_automerge_backoff_is_linear_with_no_trailing_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_run(monkeypatch, _always_failing_gh(_cp(returncode=1, stderr="nope")))
    sleeps: list[float] = []

    result = _mod.arm_automerge(
        42, head_sha=_SHA, attempts=4, backoff_seconds=2.0, sleep=sleeps.append
    )

    assert result.status == "failed"
    assert result.attempts == 4
    assert sleeps == [2.0, 4.0, 6.0]


def test_arm_automerge_single_attempt_never_sleeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_run(monkeypatch, _always_failing_gh(_cp(returncode=1, stderr="nope")))
    sleeps: list[float] = []

    result = _mod.arm_automerge(
        42, head_sha=_SHA, attempts=1, backoff_seconds=5.0, sleep=sleeps.append
    )

    assert result.attempts == 1
    assert sleeps == []


def test_arm_automerge_readback_failure_counts_as_not_armed_with_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "merge"]:
            return _cp()
        return _cp(returncode=1, stderr="HTTP 502 from gh pr view")

    _patch_run(monkeypatch, _handler)

    result = _mod.arm_automerge(
        42, head_sha=_SHA, attempts=2, backoff_seconds=0.0, sleep=lambda _s: None
    )

    assert result.status == "failed"
    assert result.gh_exit_code == 0
    assert result.gh_stderr == "HTTP 502 from gh pr view"
    assert "read-back failed" in result.detail


def test_arm_automerge_truncates_gh_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    long_stderr = "x" * (_mod.GH_STDERR_LIMIT * 2)
    _patch_run(monkeypatch, _always_failing_gh(_cp(returncode=1, stderr=long_stderr)))

    result = _mod.arm_automerge(
        42, head_sha=_SHA, attempts=1, backoff_seconds=0.0, sleep=lambda _s: None
    )

    assert len(result.gh_stderr) == _mod.GH_STDERR_LIMIT


@pytest.mark.parametrize(
    ("view", "expected_error"),
    [
        (_cp(returncode=1, stderr=""), "gh pr view exited 1"),
        (_cp(stdout="not json"), "could not parse gh pr view output"),
        (_cp(stdout="[]"), "not a JSON object"),
    ],
)
def test_read_back_automerge_failure_shapes(
    monkeypatch: pytest.MonkeyPatch,
    view: subprocess.CompletedProcess[str],
    expected_error: str,
) -> None:
    _patch_run(monkeypatch, lambda _cmd: view)

    state, armed, error = _mod._read_back_automerge(42)

    assert (state, armed) == ("", False)
    assert expected_error in error


def test_read_back_automerge_ignores_non_string_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_run(monkeypatch, lambda _cmd: _cp(stdout='{"state": 7}'))

    assert _mod._read_back_automerge(42) == ("", False, "")


def test_cmd_arm_automerge_gh_missing_is_invocation_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: None)
    args = _mod.build_parser().parse_args(
        ["arm-automerge", _ARM_PR, "--head-sha", _SHA]
    )

    assert _mod.cmd_arm_automerge(args) == 2
    assert "`gh` CLI not found" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("flag", "value", "message"),
    [
        ("--attempts", "0", "--attempts must be >= 1"),
        ("--backoff-seconds", "-1", "--backoff-seconds must be >= 0"),
    ],
)
def test_cmd_arm_automerge_rejects_out_of_range_options(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag: str,
    value: str,
    message: str,
) -> None:
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")
    calls = _patch_run(monkeypatch, lambda _cmd: _cp())
    args = _mod.build_parser().parse_args(
        ["arm-automerge", _ARM_PR, "--head-sha", _SHA, flag, value]
    )

    assert _mod.cmd_arm_automerge(args) == 2
    assert message in capsys.readouterr().err
    assert calls == []


def test_arm_automerge_parser_defaults() -> None:
    args = _mod.build_parser().parse_args(
        ["arm-automerge", _ARM_PR, "--head-sha", _SHA]
    )

    assert args.pr_number == int(_ARM_PR)
    assert args.attempts == _mod.ARM_MAX_ATTEMPTS == 4
    assert args.backoff_seconds == _mod.ARM_BACKOFF_SECONDS == 3.0
    assert args.repo_path is None
    assert args.head_sha == _SHA
    assert args.func is _mod.cmd_arm_automerge


def test_cmd_arm_automerge_defaults_repo_path_to_git_toplevel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With no --repo-path the seam is read from the repo gh acts on, not cwd."""
    repo = tmp_path / "repo"
    _write_project_config_yaml(repo, "pr:\n  auto_merge: false\n")
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")
    calls = _patch_run(monkeypatch, lambda _cmd: _cp(stdout=f"{repo}\n"))
    args = _mod.build_parser().parse_args(
        ["arm-automerge", _ARM_PR, "--head-sha", _SHA]
    )

    assert _mod.cmd_arm_automerge(args) == _mod.EXIT_ARM_DISALLOWED
    assert calls == [["git", "rev-parse", "--show-toplevel"]]


def test_cmd_arm_automerge_without_repo_path_or_git_toplevel_is_invocation_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")
    _patch_run(monkeypatch, lambda _cmd: _cp(returncode=128))
    args = _mod.build_parser().parse_args(
        ["arm-automerge", _ARM_PR, "--head-sha", _SHA]
    )

    assert _mod.cmd_arm_automerge(args) == 2
    assert "not in a git repository" in capsys.readouterr().err


def test_cmd_arm_automerge_refuses_when_pyyaml_unavailable_and_shape_unreadable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_project_config_yaml(tmp_path, "pr: {auto_merge: false}\n")
    monkeypatch.setattr(_mod, "yaml", None)
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")
    calls = _patch_run(
        monkeypatch, _with_toplevel(tmp_path, lambda _cmd: _cp(stdout=ARM_VIEW_ARMED))
    )
    args = _mod.build_parser().parse_args(
        ["arm-automerge", _ARM_PR, "--repo-path", str(tmp_path), "--head-sha", _SHA]
    )

    assert _mod.cmd_arm_automerge(args) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == _undeterminable_stderr(_NO_YAML_REASON)
    assert [c for c in calls if c[0] == "gh"] == []


def test_arm_automerge_merged_pre_read_is_noop_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_run(monkeypatch, lambda _cmd: _cp(stdout=_ARM_VIEW_MERGED))

    result = _mod.arm_automerge(
        42, head_sha=_SHA, attempts=2, backoff_seconds=0.0, sleep=lambda _s: None
    )

    assert (result.status, result.attempts, result.pr_state) == ("merged", 0, "MERGED")
    assert len(calls) == 1


def test_arm_automerge_post_read_armed_returns_after_one_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    views = iter([ARM_VIEW_OPEN, ARM_VIEW_ARMED])

    def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "merge"]:
            return _cp(returncode=1, stderr="already queued")
        return _cp(stdout=next(views))

    _patch_run(monkeypatch, _handler)

    result = _mod.arm_automerge(
        42, head_sha=_SHA, attempts=3, backoff_seconds=0.0, sleep=lambda _s: None
    )

    assert (result.status, result.attempts) == ("armed", 1)
    assert result.gh_exit_code == 1


def test_arm_automerge_nonzero_exit_with_readback_failure_names_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "merge"]:
            return _cp(returncode=1, stderr="merge boom")
        return _cp(returncode=1, stderr="view boom")

    _patch_run(monkeypatch, _handler)

    result = _mod.arm_automerge(
        42, head_sha=_SHA, attempts=1, backoff_seconds=0.0, sleep=lambda _s: None
    )

    assert result.gh_stderr == "merge boom"
    assert "exited 1" in result.detail
    assert "read-back failed: view boom" in result.detail


def test_arm_automerge_exit_zero_null_readback_detail_in_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_run(monkeypatch, _always_failing_gh(_cp()))

    result = _mod.arm_automerge(
        42, head_sha=_SHA, attempts=1, backoff_seconds=0.0, sleep=lambda _s: None
    )

    assert result.gh_stderr == ""
    assert "read back null (#1140)" in result.detail


def test_cmd_arm_automerge_reports_failure_and_success_in_process(
    monkeypatch: pytest.MonkeyPatch,
    arm_repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")
    monkeypatch.setattr(_mod.time, "sleep", lambda _s: None)
    argv = [
        "arm-automerge",
        _ARM_PR,
        "--repo-path",
        str(arm_repo),
        "--head-sha",
        _SHA,
        "--attempts",
        "1",
    ]

    _patch_run(
        monkeypatch,
        _with_toplevel(arm_repo, _always_failing_gh(_cp(returncode=1, stderr="nope"))),
    )
    assert _mod.cmd_arm_automerge(_mod.build_parser().parse_args(argv)) == 1
    captured = capsys.readouterr()
    assert "failed after 1/1 attempts (exit 1): nope" in captured.err
    assert json.loads(captured.out)["status"] == "failed"

    _patch_run(
        monkeypatch, _with_toplevel(arm_repo, lambda _cmd: _cp(stdout=ARM_VIEW_ARMED))
    )
    assert _mod.cmd_arm_automerge(_mod.build_parser().parse_args(argv)) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "armed"


def test_cmd_arm_automerge_binds_gh_calls_to_repo_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arm_repo: Path
) -> None:
    """gh acts on the repo whose seam was read, not on the process cwd."""
    repo = arm_repo
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")
    views = iter([ARM_VIEW_OPEN, ARM_VIEW_ARMED])

    def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "merge"]:
            return _cp()
        return _cp(stdout=next(views))

    cwds: list[Path | None] = []
    calls = _patch_run(monkeypatch, _with_toplevel(repo, _handler), cwds)
    args = _mod.build_parser().parse_args(
        ["arm-automerge", _ARM_PR, "--repo-path", str(repo), "--head-sha", _SHA]
    )

    assert _mod.cmd_arm_automerge(args) == 0
    assert [c[:3] for c in calls] == [
        ["git", "-C", str(repo)],
        ["gh", "pr", "view"],
        ["gh", "pr", "merge"],
        ["gh", "pr", "view"],
    ]
    assert cwds == [None, repo, repo, repo]


def test_arm_automerge_subdirectory_repo_path_binds_gh_to_toplevel(
    monkeypatch: pytest.MonkeyPatch, arm_repo: Path
) -> None:
    """A subdirectory --repo-path is normalized: gh runs at the toplevel."""
    root = arm_repo
    sub = root / "a" / "b"
    sub.mkdir(parents=True)
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")
    views = iter([ARM_VIEW_OPEN, ARM_VIEW_ARMED])

    def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "merge"]:
            return _cp()
        return _cp(stdout=next(views))

    cwds: list[Path | None] = []
    calls = _patch_run(monkeypatch, _with_toplevel(root, _handler), cwds)
    args = _mod.build_parser().parse_args(
        ["arm-automerge", _ARM_PR, "--repo-path", str(sub), "--head-sha", _SHA]
    )

    assert _mod.cmd_arm_automerge(args) == 0
    assert calls[0] == ["git", "-C", str(sub), "rev-parse", "--show-toplevel"]
    assert cwds == [None, root, root, root]


def test_cmd_arm_automerge_nonexistent_repo_path_is_invocation_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The is_dir() check precedes the git toplevel lookup: no call at all."""
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")
    calls = _patch_run(
        monkeypatch, _with_toplevel(tmp_path, lambda _cmd: _cp(stdout=ARM_VIEW_ARMED))
    )
    missing = tmp_path / "missing"
    args = _mod.build_parser().parse_args(
        ["arm-automerge", _ARM_PR, "--repo-path", str(missing), "--head-sha", _SHA]
    )

    assert _mod.cmd_arm_automerge(args) == 2
    assert f"--repo-path is not a directory: {missing}" in capsys.readouterr().err
    assert calls == []


def test_arm_automerge_stale_post_read_then_armed_pre_read_skips_second_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale post-merge read followed by an armed loop-top read is a no-op.

    The pre-poll at the top of the next iteration sees the PR armed, so no
    second `gh pr merge` runs even though the first one exited 1.
    """
    views = iter([ARM_VIEW_OPEN, ARM_VIEW_OPEN, ARM_VIEW_ARMED])

    def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "merge"]:
            return _cp(returncode=1, stderr="already queued")
        return _cp(stdout=next(views))

    calls = _patch_run(monkeypatch, _handler)

    result = _mod.arm_automerge(
        42, head_sha=_SHA, attempts=3, backoff_seconds=0.0, sleep=lambda _s: None
    )

    assert result.status == "armed"
    assert result.attempts == 1
    assert [c for c in calls if c[:3] == ["gh", "pr", "merge"]] == [
        ["gh", "pr", "merge", "42", "--auto", "--squash", "--match-head-commit", _SHA]
    ]


# --- ready (RFC 0016 R11, #2943) -------------------------------------------------

_READY_PR = "77"


def _ready(
    monkeypatch: pytest.MonkeyPatch, gh: ReadyGh, repo: Path, *, has_gh: bool = True
) -> int:
    monkeypatch.setattr(_mod, "run", gh)
    monkeypatch.setattr(
        _mod.shutil, "which", lambda name: f"/usr/bin/{name}" if has_gh else None
    )
    return int(_mod.main(["ready", _READY_PR, "--repo-path", str(repo)]))


def _ready_calls(gh: ReadyGh) -> list[list[str]]:
    return [call for call in gh.calls if call[:3] == ["gh", "pr", "ready"]]


def test_ready_flips_a_draft_and_reads_back(
    monkeypatch: pytest.MonkeyPatch, arm_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = ReadyGh([True, False])
    assert _ready(monkeypatch, gh, arm_repo) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ready"
    assert out["flipped"] is True
    assert _ready_calls(gh) == [["gh", "pr", "ready", _READY_PR]]
    assert all(cwd == arm_repo.resolve() for cwd in gh.cwds)


def test_ready_already_ready_makes_no_ready_call(
    monkeypatch: pytest.MonkeyPatch, arm_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = ReadyGh([False])
    assert _ready(monkeypatch, gh, arm_repo) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "already_ready"
    assert _ready_calls(gh) == []


def test_ready_gh_failure_passes_stderr_through(
    monkeypatch: pytest.MonkeyPatch, arm_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = ReadyGh([True, True], ready_rc=1, ready_stderr="GraphQL: not permitted")
    assert _ready(monkeypatch, gh, arm_repo) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["gh_stderr"] == "GraphQL: not permitted"
    assert "GraphQL: not permitted" in captured.err


def test_ready_gh_failure_does_not_trust_ready_readback(
    monkeypatch: pytest.MonkeyPatch, arm_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = ReadyGh([True, False], ready_rc=1, ready_stderr="not permitted")
    assert _ready(monkeypatch, gh, arm_repo) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "failed"
    assert result["gh_exit_code"] == 1
    assert len([call for call in gh.calls if call[:3] == ["gh", "pr", "view"]]) == 1


def test_ready_readback_still_draft_fails(
    monkeypatch: pytest.MonkeyPatch, arm_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = ReadyGh([True, True])
    assert _ready(monkeypatch, gh, arm_repo) == 1
    assert "isDraft read back true" in json.loads(capsys.readouterr().out)["detail"]


def test_ready_readback_unreadable_after_flip_fails(
    monkeypatch: pytest.MonkeyPatch, arm_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = ReadyGh([True, None])
    assert _ready(monkeypatch, gh, arm_repo) == 1
    assert "unreadable: HTTP 502" in json.loads(capsys.readouterr().out)["detail"]


def test_ready_initial_read_failure_makes_no_ready_call(
    monkeypatch: pytest.MonkeyPatch, arm_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = ReadyGh([None])
    assert _ready(monkeypatch, gh, arm_repo) == 1
    assert _ready_calls(gh) == []
    assert "could not read isDraft" in capsys.readouterr().err


@pytest.mark.parametrize(
    "stdout",
    ["not json", json.dumps([1]), json.dumps({"isDraft": "yes"})],
    ids=["unparseable", "non-object", "non-bool"],
)
def test_ready_malformed_readback_fails(
    monkeypatch: pytest.MonkeyPatch, arm_repo: Path, stdout: str
) -> None:
    gh = ReadyGh([True], view_stdout=stdout)
    assert _ready(monkeypatch, gh, arm_repo) == 1
    assert _ready_calls(gh) == []


def test_ready_without_gh_is_an_invocation_error(
    monkeypatch: pytest.MonkeyPatch, arm_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = ReadyGh([True])
    assert _ready(monkeypatch, gh, arm_repo, has_gh=False) == 2
    assert gh.calls == []
    assert "`gh` CLI not found" in capsys.readouterr().err


def test_ready_repo_path_is_normalized_and_validated(
    monkeypatch: pytest.MonkeyPatch, arm_repo: Path, tmp_path: Path
) -> None:
    sub = arm_repo / "nested"
    sub.mkdir()
    gh = ReadyGh([False])
    assert _ready(monkeypatch, gh, sub) == 0
    assert gh.cwds == [arm_repo.resolve()]
    assert _ready(monkeypatch, ReadyGh([False]), tmp_path / "missing") == 2


# --- arm-automerge: merge-time CHANGELOG freeze guard, Layer B (#3190) --------

_BASE_VIEW = ["pr", "view", _ARM_PR, "--json", "baseRefName"]
_VIEW_WITH_BASE = '{"state":"OPEN","autoMergeRequest":null,"baseRefName":"main"}'
_FREEZE_SCRIPT = _REPO_ROOT / ".claude" / "scripts" / "check_changelog_frozen.py"
_VIOLATION_JSON = json.dumps(
    {
        "ok": False,
        "mode": "merge_into",
        "since_tag": "",
        "merge_into": "origin/main",
        "head": _SHA,
        "violations": [
            {
                "tag": "v1.1.0",
                "kind": "merge_changes_released_section",
                "detail": "changed",
            }
        ],
    }
)
_CLEAN_JSON = json.dumps({"ok": True, "violations": []})

FakeAnswer = subprocess.CompletedProcess[str] | BaseException


class _FakeRun:
    """``subprocess.run`` stand-in keyed on the program: gh, git or the script."""

    def __init__(
        self,
        *,
        gh: FakeAnswer | None = None,
        git: FakeAnswer | None = None,
        script: FakeAnswer | None = None,
    ) -> None:
        self.answers: dict[str, FakeAnswer] = {
            "gh": gh or _done(0, '{"baseRefName":"main"}'),
            "git": git or _done(0),
            "script": script or _done(0, _CLEAN_JSON),
        }
        self.calls: list[tuple[str, list[str], object]] = []

    def __call__(
        self, cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        kind = cmd[0] if cmd[0] in {"gh", "git"} else "script"
        self.calls.append((kind, cmd, kwargs.get("cwd")))
        answer = self.answers[kind]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def kinds(self) -> list[str]:
        return [kind for kind, _cmd, _cwd in self.calls]


def _done(rc: int, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["x"], rc, out, err)


def _freeze_repo(root: Path, *, script: bool = True, changelog: bool = True) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if script:
        target = root / ".claude" / "scripts" / "check_changelog_frozen.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# stand-in\n", encoding="utf-8")
    if changelog:
        (root / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
    return root


def _check(
    monkeypatch: pytest.MonkeyPatch, repo: Path, fake: _FakeRun
) -> tuple[str, str, str]:
    monkeypatch.setattr(_mod.subprocess, "run", fake)
    status, reason, base = _mod.check_merge_freeze(repo, _SHA, pr_number=int(_ARM_PR))
    return status, reason, base


@pytest.mark.parametrize(
    ("script", "changelog"),
    [(False, True), (True, False), (False, False)],
    ids=["no-script", "no-changelog", "neither"],
)
def test_check_merge_freeze_skips_silently_without_its_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: bool, changelog: bool
) -> None:
    repo = _freeze_repo(tmp_path / "repo", script=script, changelog=changelog)
    fake = _FakeRun()

    assert _check(monkeypatch, repo, fake)[:2] == ("skipped", "")
    assert fake.calls == []


@pytest.mark.parametrize(
    ("gh", "needle"),
    [
        (_done(1, "", "HTTP 502"), "HTTP 502"),
        (_done(0, "not json"), "could not parse"),
        (_done(0, '{"baseRefName": ""}'), "no baseRefName"),
        (_done(0, "[]"), "no baseRefName"),
    ],
    ids=["gh-fails", "junk", "empty-base", "not-an-object"],
)
def test_check_merge_freeze_skips_when_the_base_is_unreadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gh: subprocess.CompletedProcess[str],
    needle: str,
) -> None:
    fake = _FakeRun(gh=gh)

    status, reason, _ = _check(monkeypatch, _freeze_repo(tmp_path / "r"), fake)

    assert status == "skipped"
    assert needle in reason
    assert fake.kinds() == ["gh"]


@pytest.mark.parametrize(
    ("fake", "needle", "kinds"),
    [
        (_FakeRun(git=_done(128, "", "no remote")), "git fetch", ["gh", "git"]),
        (
            _FakeRun(git=subprocess.TimeoutExpired("fetch", 30.0)),
            "timed out",
            ["gh", "git"],
        ),
        (_FakeRun(git=OSError("no git")), "no git", ["gh", "git"]),
        (_FakeRun(script=OSError("no python")), "no python", ["gh", "git", "script"]),
        (
            _FakeRun(script=subprocess.TimeoutExpired("py", 30.0)),
            "timed out",
            ["gh", "git", "script"],
        ),
        (_FakeRun(script=_done(1, "garbage")), "unparseable", ["gh", "git", "script"]),
        (
            _FakeRun(script=_done(1, _CLEAN_JSON)),
            "unparseable",
            ["gh", "git", "script"],
        ),
        (_FakeRun(script=_done(2, "", "usage")), "exited 2", ["gh", "git", "script"]),
        (
            _FakeRun(script=_done(0, "", "WARNING: x\nmore")),
            "WARNING: x",
            ["gh", "git", "script"],
        ),
    ],
    ids=[
        "fetch-fails",
        "fetch-timeout",
        "fetch-oserror",
        "script-oserror",
        "script-timeout",
        "exit-1-unparseable",
        "exit-1-ok-true",
        "exit-2",
        "exit-0-warning",
    ],
)
def test_check_merge_freeze_fails_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake: _FakeRun,
    needle: str,
    kinds: list[str],
) -> None:
    status, reason, _ = _check(monkeypatch, _freeze_repo(tmp_path / "r"), fake)

    assert status == "skipped"
    assert needle in reason
    assert fake.kinds() == kinds


def test_check_merge_freeze_ok_on_a_clean_exit_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    status, reason, base = _check(monkeypatch, _freeze_repo(tmp_path / "r"), _FakeRun())

    assert (status, reason, base) == ("ok", "", "main")


def test_check_merge_freeze_refuses_only_a_definite_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _freeze_repo(tmp_path / "r")
    fake = _FakeRun(script=_done(1, _VIOLATION_JSON))

    status, reason, base = _check(monkeypatch, repo, fake)

    assert (status, base) == ("refused", "main")
    assert "v1.1.0 (changed)" in reason
    assert "cw worktree changelog-sync --base main" in reason
    script_cmd = fake.calls[2][1]
    assert script_cmd[0] == sys.executable
    assert script_cmd[1] == str(
        repo / ".claude" / "scripts" / "check_changelog_frozen.py"
    )
    assert script_cmd[2:] == [
        "--merge-into",
        "origin/main",
        "--head",
        _SHA,
        "--json",
        "--warn-on-error",
    ]
    assert fake.calls[1][1][0] == "git"
    assert fake.calls[1][1][1:] == [
        "fetch",
        "--no-tags",
        "origin",
        "+refs/heads/main:refs/remotes/origin/main",
    ]


def test_check_merge_freeze_runs_every_subprocess_in_the_repo_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _freeze_repo(tmp_path / "r")
    fake = _FakeRun(script=_done(1, _VIOLATION_JSON))

    _check(monkeypatch, repo, fake)

    assert fake.kinds() == ["gh", "git", "script"]
    assert fake.calls[0][1] == ["gh", *_BASE_VIEW]
    assert [cwd for _kind, _cmd, cwd in fake.calls] == [repo, repo, repo]


def _arm_args(repo: Path) -> object:
    return _mod.build_parser().parse_args(
        ["arm-automerge", _ARM_PR, "--repo-path", str(repo), "--head-sha", _SHA]
    )


def _armed_after_merge_gh() -> Callable[[list[str]], subprocess.CompletedProcess[str]]:
    """``gh`` answers: an OPEN un-armed view until a ``pr merge``, armed after."""
    merged: list[bool] = []

    def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "merge"]:
            merged.append(True)
            return _cp()
        return _cp(stdout=ARM_VIEW_ARMED if merged else ARM_VIEW_OPEN)

    return _handler


def _refusal_result() -> object:
    return _mod.ArmResult(
        pr_number=42,
        max_attempts=4,
        status="failed",
        attempts=0,
        gh_stderr="changelog_merge_freeze: v1.1.0",
        detail="changelog_merge_freeze: refused",
    )


@pytest.mark.parametrize(
    "view", [ARM_VIEW_ARMED, _ARM_VIEW_MERGED], ids=["armed", "merged"]
)
def test_arm_automerge_before_arm_skipped_when_already_done(
    monkeypatch: pytest.MonkeyPatch, view: str
) -> None:
    _patch_run(monkeypatch, lambda _cmd: _cp(stdout=view))
    hook_calls: list[str] = []

    def _hook() -> None:
        hook_calls.append("hook")

    result = _mod.arm_automerge(42, head_sha=_SHA, before_arm=_hook)

    assert hook_calls == []
    assert result.attempts == 0
    assert result.status in {"armed", "merged"}


def test_arm_automerge_before_arm_runs_once_before_the_first_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "merge"]:
            events.append("merge")
            return _cp(returncode=1, stderr="nope")
        events.append("view")
        return _cp(stdout=ARM_VIEW_OPEN)

    _patch_run(monkeypatch, _handler)

    def _hook() -> None:
        events.append("hook")

    result = _mod.arm_automerge(
        42,
        head_sha=_SHA,
        attempts=3,
        backoff_seconds=0.0,
        sleep=lambda _s: None,
        before_arm=_hook,
    )

    assert result.attempts == 3
    assert events.count("hook") == 1
    assert events[:4] == ["view", "hook", "merge", "view"]
    assert events.index("hook") < events.index("merge")


def test_arm_automerge_before_arm_refusal_is_returned_with_no_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_run(monkeypatch, lambda _cmd: _cp(stdout=ARM_VIEW_OPEN))
    refusal = _refusal_result()

    result = _mod.arm_automerge(42, head_sha=_SHA, before_arm=lambda: refusal)

    assert result is refusal
    assert [c for c in calls if c[:3] == ["gh", "pr", "merge"]] == []


def test_cmd_arm_automerge_already_armed_never_runs_the_freeze_guard(
    arm_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")

    def _must_not_run(*_a: object, **_k: object) -> object:
        msg = "the freeze guard must not run for an already armed PR"
        raise AssertionError(msg)

    monkeypatch.setattr(_mod, "check_merge_freeze", _must_not_run)
    _patch_run(
        monkeypatch,
        _with_toplevel(arm_repo, lambda _cmd: _cp(stdout=ARM_VIEW_ARMED)),
    )

    code = _mod.cmd_arm_automerge(_arm_args(arm_repo))

    assert code == 0
    assert json.loads(capsys.readouterr().out)["status"] == "armed"


def test_cmd_arm_automerge_refusal_never_arms(
    arm_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = _mod.MergeFreezeCheck("refused", "changelog_merge_freeze: v1.1.0", "main")
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")
    monkeypatch.setattr(_mod, "check_merge_freeze", lambda *_a, **_k: refusal)
    calls = _patch_run(
        monkeypatch,
        _with_toplevel(arm_repo, lambda _cmd: _cp(stdout=ARM_VIEW_OPEN)),
    )

    code = _mod.cmd_arm_automerge(_arm_args(arm_repo))
    captured = capsys.readouterr()

    assert code == 1
    assert [c for c in calls if c[:3] == ["gh", "pr", "merge"]] == []
    out = json.loads(captured.out)
    assert (out["status"], out["attempts"]) == ("failed", 0)
    assert out["gh_stderr"] == "changelog_merge_freeze: v1.1.0"
    assert out["detail"] == (
        "changelog_merge_freeze: arm refused before any gh pr merge call; merging"
        " this PR into origin/main would change a released CHANGELOG section"
    )
    assert captured.err == "ERROR: changelog_merge_freeze: v1.1.0\n"


def test_cmd_arm_automerge_skip_with_a_reason_warns_and_arms(
    arm_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    skip = _mod.MergeFreezeCheck("skipped", "git fetch origin main exited 128", "main")
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")
    monkeypatch.setattr(_mod, "check_merge_freeze", lambda *_a, **_k: skip)
    calls = _patch_run(monkeypatch, _with_toplevel(arm_repo, _armed_after_merge_gh()))

    code = _mod.cmd_arm_automerge(_arm_args(arm_repo))
    err = capsys.readouterr().err

    assert code == 0
    assert len([c for c in calls if c[:3] == ["gh", "pr", "merge"]]) == 1
    assert err == (
        "WARNING: changelog_merge_freeze not evaluated (git fetch origin main"
        " exited 128); arming without the merge-time check\n"
    )


def test_merge_freeze_refusal_text_is_capped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_violations = {
        "ok": False,
        "violations": [
            {"tag": f"v1.{n}.0", "kind": "k", "detail": "changed"} for n in range(300)
        ],
    }
    fake = _FakeRun(script=_done(1, json.dumps(long_violations)))

    status, reason, _ = _check(monkeypatch, _freeze_repo(tmp_path / "r"), fake)

    assert status == "refused"
    assert len(reason) == _mod.GH_STDERR_LIMIT
    assert reason.startswith("changelog_merge_freeze: ")


@pytest.fixture
def cut_clone(
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> ReleaseMovedRepo:
    """The cut-straddle worker clone, carrying the real freeze script."""
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
    scenario = cut_straddle_repo(tmp_path, make_git_repo)
    target = scenario.clone / ".claude" / "scripts" / "check_changelog_frozen.py"
    target.parent.mkdir(parents=True)
    target.write_text(_FREEZE_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    return scenario


def test_arm_automerge_refuses_a_merge_into_a_released_section(
    tmp_path: Path, cut_clone: ReleaseMovedRepo
) -> None:
    fake_bin = stub_gh_arm(
        tmp_path, [(0, "", ARM_VIEW_ARMED)], initial_view=_VIEW_WITH_BASE
    )

    result = _run_arm(cut_clone.clone, fake_bin, head_sha=cut_clone.branch_sha)

    assert result.returncode == 1, result.stderr
    assert _merge_count(fake_bin) == 0
    out = json.loads(result.stdout)
    assert (out["status"], out["attempts"]) == ("failed", 0)
    assert out["gh_stderr"].startswith("changelog_merge_freeze:")
    assert "cw worktree changelog-sync --base main" in out["gh_stderr"]
    assert out["detail"].startswith("changelog_merge_freeze:")
    assert "ERROR:" in result.stderr
    assert_gh_calls(fake_bin, [_BASE_VIEW, _VIEW, _BASE_VIEW])


def test_arm_automerge_already_armed_pr_is_not_refused_by_a_release_cut(
    tmp_path: Path, cut_clone: ReleaseMovedRepo
) -> None:
    fake_bin = stub_gh_arm(
        tmp_path, [(0, "", ARM_VIEW_ARMED)], initial_view=ARM_VIEW_ARMED
    )

    result = _run_arm(cut_clone.clone, fake_bin, head_sha=cut_clone.branch_sha)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "armed"
    assert_gh_calls(fake_bin, [_BASE_VIEW, _VIEW])
    assert _merge_count(fake_bin) == 0


def test_arm_automerge_ignores_an_inherited_git_dir(
    tmp_path: Path,
    cut_clone: ReleaseMovedRepo,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoy = make_git_repo("decoy")
    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
    fake_bin = stub_gh_arm(
        tmp_path, [(0, "", ARM_VIEW_ARMED)], initial_view=_VIEW_WITH_BASE
    )

    result = _run_arm(cut_clone.clone, fake_bin, head_sha=cut_clone.branch_sha)

    assert result.returncode == 1, result.stderr
    assert json.loads(result.stdout)["gh_stderr"].startswith("changelog_merge_freeze:")


def test_arm_automerge_arms_once_the_changelog_is_synced(
    tmp_path: Path, cut_clone: ReleaseMovedRepo
) -> None:
    synced = sync_changelog(cut_clone.clone, "main")
    assert synced.state == "moved"
    assert synced.head_sha is not None
    fake_bin = stub_gh_arm(
        tmp_path, [(0, "", ARM_VIEW_ARMED)], initial_view=_VIEW_WITH_BASE
    )

    result = _run_arm(cut_clone.clone, fake_bin, head_sha=synced.head_sha)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "armed"
    merge = [*_MERGE[:-1], synced.head_sha]
    assert_gh_calls(fake_bin, [_BASE_VIEW, _VIEW, _BASE_VIEW, merge, _VIEW])
    assert "WARNING" not in result.stderr


def _repair_head(cut_clone: ReleaseMovedRepo, repair_changelog: str) -> str:
    """Land a stray bullet in released 1.1.0 on origin/main; return a repair head.

    The head is a local commit on top of the drifted main whose CHANGELOG is
    *repair_changelog*, so ``--merge-into origin/main`` merges it cleanly.
    """
    clone = cut_clone.clone
    drifted = CL_MAIN.replace(
        "- Beta fix (#2).\n", "- Beta fix (#2).\n- Stray (#9).\n", 1
    )
    git_in(clone, "checkout", "-q", "-b", "drift", cut_clone.main_sha)
    commit_files(clone, {"CHANGELOG.md": drifted}, "stray bullet in a released section")
    git_in(clone, "push", "origin", "HEAD:main")
    return commit_files(clone, {"CHANGELOG.md": repair_changelog}, "repair")


def test_arm_automerge_arms_a_pr_that_restores_a_released_section_to_its_tag(
    tmp_path: Path, cut_clone: ReleaseMovedRepo
) -> None:
    head = _repair_head(cut_clone, CL_MAIN)
    fake_bin = stub_gh_arm(
        tmp_path, [(0, "", ARM_VIEW_ARMED)], initial_view=_VIEW_WITH_BASE
    )

    result = _run_arm(cut_clone.clone, fake_bin, head_sha=head)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "armed"
    merge = [*_MERGE[:-1], head]
    assert_gh_calls(fake_bin, [_BASE_VIEW, _VIEW, _BASE_VIEW, merge, _VIEW])
    assert "WARNING" not in result.stderr


def test_arm_automerge_still_refuses_a_change_away_from_the_tag(
    tmp_path: Path, cut_clone: ReleaseMovedRepo
) -> None:
    away = CL_MAIN.replace(
        "- Beta fix (#2).\n", "- Beta fix (#2).\n- Another (#8).\n", 1
    )
    head = _repair_head(cut_clone, away)
    fake_bin = stub_gh_arm(
        tmp_path, [(0, "", ARM_VIEW_ARMED)], initial_view=_VIEW_WITH_BASE
    )

    result = _run_arm(cut_clone.clone, fake_bin, head_sha=head)

    assert result.returncode == 1, result.stderr
    assert _merge_count(fake_bin) == 0
    assert json.loads(result.stdout)["gh_stderr"].startswith("changelog_merge_freeze:")


def test_arm_automerge_fetch_failure_warns_and_arms(
    tmp_path: Path, arm_repo: Path
) -> None:
    _freeze_repo(arm_repo)
    fake_bin = stub_gh_arm(
        tmp_path, [(0, "", ARM_VIEW_ARMED)], initial_view=_VIEW_WITH_BASE
    )

    result = _run_arm(arm_repo, fake_bin)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "armed"
    assert "WARNING: changelog_merge_freeze not evaluated" in result.stderr
    assert_gh_calls(fake_bin, [_VIEW, _BASE_VIEW, _MERGE, _VIEW])


# --- ci-hold: per-worktree CI-evidence hold on arming (#3618) ---

_HOLD_FILE = "cw-ci-evidence-hold.json"
_HOLD_GATES = [{"gate": "lint", "checks": ["ci / lint"]}]
_ABSENT_SHA = "f" * 40
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_HOLD_STDERR_HEAD = "ci-evidence hold active for head "
_HOLD_STDERR_TAIL = (
    ": mapped CI checks are not yet proven green, so arming is withheld. "
    "This is a deliberate wait released by cw dev-queue requeue, "
    "not a pr.auto_merge opt-out."
)
_HOLD_DETAIL_TAIL = (
    " -- no gh call made; released by cw dev-queue requeue, not a pr.auto_merge opt-out"
)
_UNDO = "ci-hold release"


@pytest.fixture
def hold_wt(arm_repo: Path, tmp_path: Path) -> Path:
    """A real linked worktree on branch ``feat``, one commit past ``main``."""
    wt = tmp_path / "wt"
    git_in(arm_repo, "worktree", "add", "-b", "feat", str(wt))
    _commit(wt, "feature work")
    return wt


@pytest.fixture(params=["main-checkout", "linked-worktree"])
def hold_repo(request: pytest.FixtureRequest, arm_repo: Path, tmp_path: Path) -> Path:
    """Both marker-path shapes: relative ``.git/...`` and absolute worktree git dir."""
    if request.param == "main-checkout":
        return arm_repo
    wt = tmp_path / "wt"
    git_in(arm_repo, "worktree", "add", "-b", "feat", str(wt))
    return wt


def _hold(
    repo: Path, sub: str, *extra: str, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "ci-hold",
            sub,
            *extra,
            "--repo-path",
            str(repo),
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
    )


def _hold_set(repo: Path, gates: object = None) -> dict[str, object]:
    raw = json.dumps(_HOLD_GATES if gates is None else gates)
    result = _hold(repo, "set", "--base", "main", "--gates-json", raw)
    assert result.returncode == 0, result.stderr
    payload: dict[str, object] = json.loads(result.stdout)
    return payload


def _hold_status(repo: Path) -> dict[str, object]:
    result = _hold(repo, "status", "--json")
    assert result.returncode == 0, result.stderr
    payload: dict[str, object] = json.loads(result.stdout)
    return payload


def _hold_marker(repo: Path) -> Path:
    path = Path(git_in(repo, "rev-parse", "--git-path", _HOLD_FILE))
    return path if path.is_absolute() else repo / path


def _head(repo: Path) -> str:
    return git_in(repo, "rev-parse", "HEAD")


def _commit(repo: Path, message: str = "work") -> str:
    git_in(repo, "commit", "--allow-empty", "-m", message)
    return _head(repo)


def _fake_gh(tmp_path: Path, label: str) -> Path:
    root = tmp_path / label
    root.mkdir()
    return stub_gh_arm(root, [(0, "", ARM_VIEW_ARMED)])


def _assert_withheld(repo: Path, tmp_path: Path, head: str) -> None:
    """check-automerge-allowed and arm-automerge both refuse, reusing exits 1 / 3."""
    allowed = _run_check_allowed(repo)
    assert (allowed.stdout.strip(), allowed.returncode) == ("false", 1)
    assert f"{_HOLD_STDERR_HEAD}{head[:8]}{_HOLD_STDERR_TAIL}" in allowed.stderr
    assert _UNDO in allowed.stderr
    fake_bin = _fake_gh(tmp_path, "gh_withheld")
    armed = _run_arm(repo, fake_bin, head_sha=head)
    assert armed.returncode == 3, armed.stderr
    out = json.loads(armed.stdout)
    assert out["status"] == "skipped"
    assert out["attempts"] == 0
    expected = f"{_HOLD_STDERR_HEAD}{head[:8]}{_HOLD_DETAIL_TAIL}"
    assert expected in out["detail"]
    assert _UNDO in out["detail"]
    assert expected in armed.stderr
    assert gh_calls(fake_bin) == []


def _assert_arms(repo: Path, tmp_path: Path, head: str) -> None:
    """With no enforced hold the seam behaves exactly as it did without one."""
    allowed = _run_check_allowed(repo)
    assert (allowed.stdout.strip(), allowed.returncode) == ("true", 0)
    assert _HOLD_STDERR_HEAD not in allowed.stderr
    fake_bin = _fake_gh(tmp_path, "gh_arms")
    armed = _run_arm(repo, fake_bin, head_sha=head)
    assert armed.returncode == 0, armed.stderr
    assert json.loads(armed.stdout)["status"] == "armed"
    assert _merge_count(fake_bin) == 1


def test_ci_hold_round_trip_set_status_release(hold_repo: Path) -> None:
    head = _head(hold_repo)

    out = _hold_set(hold_repo)

    marker = _hold_marker(hold_repo)
    assert out["hold"] == "set"
    assert out["head"] == head
    assert out["gates"] == _HOLD_GATES
    assert Path(str(out["path"])) == marker
    assert marker.is_file()
    assert git_in(hold_repo, "status", "--porcelain") == ""
    record = json.loads(marker.read_text(encoding="utf-8"))
    assert set(record) == {"head", "branch", "base", "gates", "recorded"}
    assert record["branch"] == git_in(hold_repo, "branch", "--show-current")
    assert record["base"] == "main"
    status = _hold_status(hold_repo)
    assert status == {
        "state": "active",
        "evaluated": True,
        "head": head,
        "recorded_head": head,
        "gates": _HOLD_GATES,
        "base": "main",
        "recorded": record["recorded"],
    }
    released = _hold(hold_repo, "release")
    assert released.returncode == 0, released.stderr
    assert json.loads(released.stdout) == {"hold": "released", "was": "active"}
    assert not marker.exists()
    assert _hold_status(hold_repo)["state"] == "none"
    again = _hold(hold_repo, "release")
    assert again.returncode == 0
    assert json.loads(again.stdout) == {"hold": "released", "was": "none"}


def test_ci_hold_status_none_shape(hold_wt: Path) -> None:
    assert _hold_status(hold_wt) == {
        "state": "none",
        "evaluated": True,
        "head": _head(hold_wt),
        "recorded_head": None,
        "gates": [],
        "base": None,
        "recorded": None,
    }


def test_ci_hold_set_empty_array_clears_marker(hold_wt: Path, tmp_path: Path) -> None:
    _hold_set(hold_wt)
    head = _head(hold_wt)
    _assert_withheld(hold_wt, tmp_path, head)

    cleared = _hold(hold_wt, "set", "--base", "main", "--gates-json", "[]")

    assert cleared.returncode == 0, cleared.stderr
    assert json.loads(cleared.stdout) == {"hold": "cleared"}
    assert not _hold_marker(hold_wt).exists()
    _assert_arms(hold_wt, tmp_path, head)
    idempotent = _hold(hold_wt, "set", "--base", "main", "--gates-json", "[]")
    assert json.loads(idempotent.stdout) == {"hold": "cleared"}


@pytest.mark.parametrize(
    "gates_json",
    [
        pytest.param("not json", id="bad-json"),
        pytest.param('{"gate": "lint"}', id="not-an-array"),
        pytest.param('["lint"]', id="element-not-an-object"),
        pytest.param('[{"gate": "lint"}]', id="missing-checks"),
        pytest.param('[{"gate": "lint", "checks": "ci"}]', id="checks-not-a-list"),
        pytest.param('[{"gate": 1, "checks": ["ci"]}]', id="gate-not-a-string"),
    ],
)
def test_ci_hold_set_rejects_bad_gates_json(hold_wt: Path, gates_json: str) -> None:
    result = _hold(hold_wt, "set", "--base", "main", "--gates-json", gates_json)

    assert result.returncode == 2
    assert result.stderr.startswith("ERROR: ")
    assert not _hold_marker(hold_wt).exists()


def test_ci_hold_set_exits_2_on_detached_head(hold_wt: Path) -> None:
    git_in(hold_wt, "checkout", "--detach")

    result = _hold(
        hold_wt,
        "set",
        "--base",
        "main",
        "--gates-json",
        '[{"gate":"g","checks":["c"]}]',
    )

    assert result.returncode == 2
    assert "detached" in result.stderr
    assert not _hold_marker(hold_wt).exists()


def test_ci_hold_set_exits_2_on_unwritable_marker(hold_wt: Path) -> None:
    marker = _hold_marker(hold_wt)
    marker.mkdir()
    (marker / "keep").write_text("x", encoding="utf-8")

    result = _hold(
        hold_wt, "set", "--base", "main", "--gates-json", json.dumps(_HOLD_GATES)
    )

    assert result.returncode == 2
    assert result.stderr.startswith("ERROR: ")


def test_ci_hold_release_exits_1_when_marker_cannot_be_removed(hold_wt: Path) -> None:
    marker = _hold_marker(hold_wt)
    marker.mkdir()
    (marker / "keep").write_text("x", encoding="utf-8")

    result = _hold(hold_wt, "release")

    assert result.returncode == 1
    assert result.stderr.startswith("ERROR: ")
    assert marker.is_dir()


@pytest.mark.parametrize("sub", ["set", "status", "release"])
def test_ci_hold_rejects_a_non_directory_repo_path(tmp_path: Path, sub: str) -> None:
    extra = ["--base", "main", "--gates-json", "[]"] if sub == "set" else []

    result = _hold(tmp_path / "missing", sub, *extra)

    assert result.returncode == 2
    assert "--repo-path is not a directory" in result.stderr


def test_ci_hold_help_strings() -> None:
    def help_of(*argv: str) -> str:
        done = subprocess.run(
            [sys.executable, str(_SCRIPT), *argv, "--help"],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "COLUMNS": "400"},
        )
        assert done.returncode == 0, done.stderr
        return " ".join(done.stdout.split())

    assert (
        "Per-worktree hold that stops arm-automerge and check-automerge-allowed "
        "from arming a PR whose mapped CI checks are not yet proven green "
        "(set | status | release)"
    ) in help_of()
    sub_help = help_of("ci-hold")
    assert (
        "Record a hold for the current HEAD and the given deferred gates; an "
        "empty --gates-json array clears any hold"
    ) in sub_help
    assert "Print the hold state as JSON: none | active | stale | corrupt" in sub_help
    assert "Remove the hold (idempotent)" in sub_help


def test_check_automerge_allowed_refuses_under_hold_from_cwd(hold_wt: Path) -> None:
    """Without --repo-path the hold is read from the cwd's git toplevel."""
    _hold_set(hold_wt)

    result = subprocess.run(
        [sys.executable, str(_SCRIPT), "check-automerge-allowed"],
        capture_output=True,
        text=True,
        check=False,
        cwd=hold_wt,
    )

    assert (result.stdout.strip(), result.returncode) == ("false", 1)
    assert _HOLD_STDERR_HEAD in result.stderr


def test_pr_auto_merge_false_wins_over_the_hold(hold_wt: Path) -> None:
    _hold_set(hold_wt)
    _write_project_config_yaml(hold_wt, "pr:\n  auto_merge: false\n")

    allowed = _run_check_allowed(hold_wt)

    assert (allowed.stdout.strip(), allowed.returncode) == ("false", 1)
    assert _HOLD_STDERR_HEAD not in allowed.stderr


def test_arm_pr_auto_merge_false_detail_wins_over_the_hold(
    hold_wt: Path, tmp_path: Path
) -> None:
    _hold_set(hold_wt)
    _write_project_config_yaml(hold_wt, "pr:\n  auto_merge: false\n")
    fake_bin = _fake_gh(tmp_path, "gh_cfg")

    armed = _run_arm(hold_wt, fake_bin, head_sha=_head(hold_wt))

    assert armed.returncode == 3
    assert json.loads(armed.stdout)["detail"] == _SEAM_DISALLOWED_DETAIL
    assert gh_calls(fake_bin) == []


def test_hold_enforced_at_set_head(hold_repo: Path, tmp_path: Path) -> None:
    _hold_set(hold_repo)

    _assert_withheld(hold_repo, tmp_path, _head(hold_repo))


def _merge_base_commit(repo: Path) -> None:
    """Merge a new commit from a side branch into the current branch."""
    current = git_in(repo, "branch", "--show-current")
    git_in(repo, "checkout", "-b", "side", "HEAD~1")
    _commit(repo, "side")
    git_in(repo, "checkout", current)
    git_in(repo, "merge", "--no-ff", "-m", "merge side", "side")


@pytest.mark.parametrize("shape", ["one-commit", "chain-of-three", "merge-commit"])
def test_descendant_head_stays_held(hold_wt: Path, tmp_path: Path, shape: str) -> None:
    """Case 1: any later commit on the branch leaves the hold in force."""
    recorded = _head(hold_wt)
    _hold_set(hold_wt)
    if shape == "one-commit":
        _commit(hold_wt, "autofix")
    elif shape == "chain-of-three":
        for n in range(3):
            _commit(hold_wt, f"step {n}")
    else:
        _merge_base_commit(hold_wt)
    head = _head(hold_wt)
    assert head != recorded

    status = _hold_status(hold_wt)

    assert status["state"] == "active"
    assert status["evaluated"] is True
    assert status["head"] == head
    assert status["recorded_head"] == recorded
    _assert_withheld(hold_wt, tmp_path, head)


def _orphan_commit(repo: Path) -> str:
    return git_in(repo, "commit-tree", _EMPTY_TREE, "-m", "unrelated root")


def _sibling_commit(repo: Path) -> str:
    return git_in(repo, "commit-tree", "HEAD~1^{tree}", "-p", "HEAD~1", "-m", "sib")


@pytest.mark.parametrize(
    "move", ["unrelated-root", "sibling", "back-to-ancestor", "other-branch"]
)
def test_non_descendant_hold_reads_stale(
    hold_wt: Path, tmp_path: Path, move: str
) -> None:
    """Case 2: a hold whose head is no ancestor of HEAD, or another branch, is stale."""
    _hold_set(hold_wt)
    recorded = _head(hold_wt)
    if move == "unrelated-root":
        git_in(hold_wt, "reset", "--hard", _orphan_commit(hold_wt))
    elif move == "sibling":
        git_in(hold_wt, "reset", "--hard", _sibling_commit(hold_wt))
    elif move == "back-to-ancestor":
        git_in(hold_wt, "reset", "--hard", "HEAD~1")
    else:
        git_in(hold_wt, "switch", "-c", "other")
    head = _head(hold_wt)

    status = _hold_status(hold_wt)

    assert status["state"] == "stale"
    assert status["evaluated"] is True
    assert status["recorded_head"] == recorded
    assert (head == recorded) is (move == "other-branch")
    _assert_arms(hold_wt, tmp_path, head)


def _write_marker(repo: Path, **overrides: object) -> None:
    record: dict[str, object] = {
        "head": _head(repo),
        "branch": git_in(repo, "branch", "--show-current"),
        "base": "main",
        "gates": _HOLD_GATES,
        "recorded": "2026-11-13T00:00:00+00:00",
    }
    record.update(overrides)
    marker = _hold_marker(repo)
    marker.write_text(json.dumps(record), encoding="utf-8")


def test_ancestry_error_reads_active_and_enforces(
    hold_wt: Path, tmp_path: Path
) -> None:
    """Case 3a: merge-base exits 128 for an absent well-formed object."""
    _write_marker(hold_wt, head=_ABSENT_SHA)

    status = _hold_status(hold_wt)

    assert status["state"] == "active"
    assert status["evaluated"] is False
    _assert_withheld(hold_wt, tmp_path, _head(hold_wt))


@pytest.mark.parametrize(
    "boom",
    [
        pytest.param(OSError("no git"), id="oserror"),
        pytest.param(subprocess.TimeoutExpired(cmd="git", timeout=30.0), id="timeout"),
    ],
)
def test_ancestry_launch_failure_reads_active(
    monkeypatch: pytest.MonkeyPatch, hold_wt: Path, boom: BaseException
) -> None:
    """Case 3b: a launch failure or timeout cannot prove staleness."""
    _hold_set(hold_wt)
    head = _head(hold_wt)

    real_bounded = _mod._bounded

    def _raise(cmd: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        if "merge-base" in cmd:
            raise boom
        done: subprocess.CompletedProcess[str] = real_bounded(cmd, cwd=cwd)
        return done

    monkeypatch.setattr(_mod, "_bounded", _raise)

    assert _mod._recorded_is_ancestor(hold_wt, head, head) is None
    state = _mod._hold_state(hold_wt, head)
    assert (state.state, state.evaluated) == ("active", False)


@pytest.mark.parametrize(
    ("returncode", "expected"), [(0, True), (1, False), (128, None), (2, None)]
)
def test_recorded_is_ancestor_maps_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    returncode: int,
    expected: bool | None,
) -> None:
    calls: list[list[str]] = []

    def _fake(cmd: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, returncode, "", "")

    monkeypatch.setattr(_mod, "_bounded", _fake)

    assert _mod._recorded_is_ancestor(tmp_path, "a" * 40, "b" * 40) is expected
    assert len(calls) == 1
    assert calls[0][0] == "git"
    assert calls[0][1:] == [
        "-C",
        str(tmp_path),
        "merge-base",
        "--is-ancestor",
        "a" * 40,
        "b" * 40,
    ]


def test_detached_head_at_descendant_stays_held(hold_wt: Path, tmp_path: Path) -> None:
    """Case 3c: an undeterminable branch does not by itself make a hold stale."""
    _hold_set(hold_wt)
    _commit(hold_wt, "autofix")
    git_in(hold_wt, "checkout", "--detach")
    head = _head(hold_wt)

    status = _hold_status(hold_wt)

    assert status["state"] == "active"
    assert status["evaluated"] is False
    _assert_withheld(hold_wt, tmp_path, head)


def test_detached_head_at_non_descendant_is_stale_by_ancestry(
    hold_wt: Path, tmp_path: Path
) -> None:
    _hold_set(hold_wt)
    git_in(hold_wt, "checkout", "--detach", _sibling_commit(hold_wt))

    status = _hold_status(hold_wt)

    assert status["state"] == "stale"
    assert status["evaluated"] is True
    _assert_arms(hold_wt, tmp_path, _head(hold_wt))


def test_arm_head_sha_absent_from_repo_stays_enforced(
    hold_wt: Path, tmp_path: Path
) -> None:
    """Case 3d: a --head-sha that is no local object cannot be evaluated."""
    _hold_set(hold_wt)
    fake_bin = _fake_gh(tmp_path, "gh_absent")

    armed = _run_arm(hold_wt, fake_bin, head_sha=_ABSENT_SHA)

    assert armed.returncode == 3, armed.stderr
    assert json.loads(armed.stdout)["status"] == "skipped"
    assert f"{_HOLD_STDERR_HEAD}{_ABSENT_SHA[:8]}" in armed.stderr
    assert gh_calls(fake_bin) == []


@pytest.mark.parametrize(
    "marker_text",
    [
        pytest.param("not json {", id="unparseable"),
        pytest.param("[]", id="not-an-object"),
        pytest.param('{"head": "%s"}' % ("a" * 40), id="missing-keys"),
        pytest.param(None, id="non-hex-head"),
        pytest.param("", id="empty-file"),
    ],
)
def test_corrupt_marker_is_enforced(
    hold_wt: Path, tmp_path: Path, marker_text: str | None
) -> None:
    """Case 3e: an unreadable marker fails closed."""
    if marker_text is None:
        _write_marker(hold_wt, head="zz" * 20)
    else:
        _hold_marker(hold_wt).write_text(marker_text, encoding="utf-8")

    status = _hold_status(hold_wt)

    assert status["state"] == "corrupt"
    assert status["evaluated"] is False
    _assert_withheld(hold_wt, tmp_path, _head(hold_wt))
    released = _hold(hold_wt, "release")
    assert json.loads(released.stdout) == {"hold": "released", "was": "corrupt"}
    assert not _hold_marker(hold_wt).exists()


def test_unresolvable_marker_path_in_a_work_tree_reads_corrupt(
    monkeypatch: pytest.MonkeyPatch, hold_wt: Path
) -> None:
    real_git = _mod._hold_git

    def _hold_git(repo: Path, *args: str) -> str:
        if "--git-path" in args:
            return ""
        out: str = real_git(repo, *args)
        return out

    monkeypatch.setattr(_mod, "_hold_git", _hold_git)

    state = _mod._hold_state(hold_wt, _head(hold_wt))

    assert (state.state, state.evaluated) == ("corrupt", False)


def test_unresolvable_marker_path_outside_a_work_tree_reads_none(
    tmp_path: Path,
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    state = _mod._hold_state(plain, None)

    assert (state.state, state.evaluated) == ("none", True)


@pytest.mark.parametrize("how", ["release", "empty-array-set"])
def test_release_after_green_checks_lets_arming_proceed(
    hold_wt: Path, tmp_path: Path, how: str
) -> None:
    """Case 4: the explicit release is the only way a held head loosens."""
    _hold_set(hold_wt)
    head = _commit(hold_wt, "autofix")
    _assert_withheld(hold_wt, tmp_path, head)

    if how == "release":
        released = _hold(hold_wt, "release")
        assert json.loads(released.stdout) == {"hold": "released", "was": "active"}
    else:
        _hold(hold_wt, "set", "--base", "main", "--gates-json", "[]")

    _assert_arms(hold_wt, tmp_path, head)
    again = _hold(hold_wt, "release")
    assert again.returncode == 0
    assert json.loads(again.stdout)["was"] == "none"


def test_required_unless_automerge_disabled_downgrades_under_hold(
    monkeypatch: pytest.MonkeyPatch, hold_wt: Path
) -> None:
    _hold_set(hold_wt)
    _commit(hold_wt, "autofix")
    monkeypatch.chdir(hold_wt)

    assert _mod.resolve_effective_automerge_required(base_required=True) is False
    assert _mod.resolve_effective_monitor_required(base_required=True) is False
    assert _mod.resolve_effective_automerge_required(base_required=False) is False
    git_in(hold_wt, "reset", "--hard", "HEAD~2")
    assert _mod.resolve_effective_automerge_required(base_required=True) is True
    assert _mod.resolve_effective_monitor_required(base_required=True) is True


def test_required_stays_true_without_a_marker(
    monkeypatch: pytest.MonkeyPatch, hold_wt: Path
) -> None:
    monkeypatch.chdir(hold_wt)

    assert _mod.resolve_effective_automerge_required(base_required=True) is True


def _downgrade_warnings(payload: dict[str, object]) -> list[str]:
    """The verify warnings about a requirement downgrade (not diff-stat noise)."""
    return [w for w in _warnings(payload) if "merge-base" not in w]


def _verify_without_pr(
    monkeypatch: pytest.MonkeyPatch,
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    *flags: str,
) -> dict[str, object]:
    """`verify --json` in *repo* with only the gh calls faked (no PR for the branch)."""
    monkeypatch.chdir(repo)
    real_run = _mod.run

    def _fake_run(
        cmd: list[str], check: bool = False, capture: bool = True, **kw: object
    ) -> subprocess.CompletedProcess[str]:
        if cmd[:1] == ["gh"]:
            return subprocess.CompletedProcess(cmd, 1, "", "no pull requests found")
        done: subprocess.CompletedProcess[str] = real_run(cmd, check, capture, **kw)
        return done

    monkeypatch.setattr(_mod, "run", _fake_run)
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")
    args = _mod.build_parser().parse_args(["verify", *flags, "--json"])
    _mod.cmd_verify(args)
    payload: dict[str, object] = json.loads(capsys.readouterr().out)
    return payload


def test_verify_downgrades_under_hold_with_its_own_warning(
    monkeypatch: pytest.MonkeyPatch, hold_wt: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _hold_set(hold_wt)
    head = _commit(hold_wt, "autofix")

    payload = _verify_without_pr(
        monkeypatch, hold_wt, capsys, "--require-automerge", "--require-monitor"
    )

    assert _find_check(payload, "automerge-enabled")["required"] is False
    assert _find_check(payload, "monitor-registered")["required"] is False
    warnings = _downgrade_warnings(payload)
    assert warnings == [
        f"ci-evidence hold active for head {head[:8]} — automerge-enabled and "
        "monitor-registered treated as optional while mapped CI checks are pending"
    ]
    assert not any("pr.auto_merge" in w for w in warnings)


def test_verify_downgrades_under_hold_for_monitor_only(
    monkeypatch: pytest.MonkeyPatch, hold_wt: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _hold_set(hold_wt)

    payload = _verify_without_pr(monkeypatch, hold_wt, capsys, "--require-monitor")

    assert _find_check(payload, "monitor-registered")["required"] is False
    warnings = _downgrade_warnings(payload)
    assert len(warnings) == 1
    assert warnings[0].startswith("ci-evidence hold active for head ")


def test_verify_keeps_requirements_when_hold_is_stale(
    monkeypatch: pytest.MonkeyPatch, hold_wt: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _hold_set(hold_wt)
    git_in(hold_wt, "reset", "--hard", "HEAD~1")

    payload = _verify_without_pr(
        monkeypatch, hold_wt, capsys, "--require-automerge", "--require-monitor"
    )

    assert _find_check(payload, "automerge-enabled")["required"] is True
    assert _find_check(payload, "monitor-registered")["required"] is True
    assert _downgrade_warnings(payload) == []


def test_verify_config_false_warning_keeps_precedence_over_hold(
    monkeypatch: pytest.MonkeyPatch, hold_wt: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _hold_set(hold_wt)
    _write_project_config_yaml(hold_wt, "pr:\n  auto_merge: false\n")

    payload = _verify_without_pr(monkeypatch, hold_wt, capsys, "--require-automerge")

    warnings = _downgrade_warnings(payload)
    assert len(warnings) == 1
    assert "pr.auto_merge: false" in warnings[0]
    assert _HOLD_STDERR_HEAD not in warnings[0]


# --- ci-hold in-process twins (the subprocess cases above leave coverage blind) ---


def _hold_main(
    capsys: pytest.CaptureFixture[str], repo: Path, sub: str, *extra: str
) -> tuple[int, str, str]:
    code = _mod.main(["ci-hold", sub, *extra, "--repo-path", str(repo)])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_ci_hold_commands_in_process_round_trip(
    hold_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gates = json.dumps(_HOLD_GATES)
    code, out, _ = _hold_main(
        capsys, hold_repo, "set", "--base", "main", "--gates-json", gates
    )
    assert code == 0
    assert json.loads(out)["hold"] == "set"
    code, out, _ = _hold_main(capsys, hold_repo, "status", "--json")
    assert (code, json.loads(out)["state"]) == (0, "active")
    code, out, _ = _hold_main(capsys, hold_repo, "release")
    assert (code, json.loads(out)) == (0, {"hold": "released", "was": "active"})
    code, out, _ = _hold_main(
        capsys, hold_repo, "set", "--base", "main", "--gates-json", "[]"
    )
    assert (code, json.loads(out)) == (0, {"hold": "cleared"})


def test_ci_hold_set_in_process_error_paths(
    monkeypatch: pytest.MonkeyPatch,
    hold_wt: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gates = json.dumps(_HOLD_GATES)
    code, _, err = _hold_main(
        capsys, hold_wt, "set", "--base", "main", "--gates-json", "nope"
    )
    assert (code, err) == (2, "ERROR: --gates-json is not valid JSON\n")
    code, _, err = _hold_main(
        capsys, hold_wt, "set", "--base", "main", "--gates-json", "{}"
    )
    assert code == 2
    assert "must be a JSON array" in err
    with monkeypatch.context() as patch:
        patch.setattr(_mod, "_local_head", lambda _repo: None)
        code, _, err = _hold_main(
            capsys, hold_wt, "set", "--base", "main", "--gates-json", gates
        )
    assert (code, err) == (2, "ERROR: cannot resolve HEAD to record the hold\n")
    git_in(hold_wt, "checkout", "--detach")
    code, _, err = _hold_main(
        capsys, hold_wt, "set", "--base", "main", "--gates-json", gates
    )
    assert code == 2
    assert "detached HEAD" in err
    git_in(hold_wt, "switch", "feat")
    marker = _hold_marker(hold_wt)
    marker.mkdir()
    (marker / "keep").write_text("x", encoding="utf-8")
    for raw in (gates, "[]"):
        code, _, err = _hold_main(
            capsys, hold_wt, "set", "--base", "main", "--gates-json", raw
        )
        assert code == 2
        assert err.startswith("ERROR: could not ")
    assert not (marker.parent / f"{marker.name}.tmp").exists()


def test_ci_hold_commands_in_process_unresolvable_git_path(
    monkeypatch: pytest.MonkeyPatch,
    hold_wt: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real_git = _mod._hold_git

    def _hold_git(repo: Path, *args: str) -> str:
        if "--git-path" in args:
            return ""
        out: str = real_git(repo, *args)
        return out

    monkeypatch.setattr(_mod, "_hold_git", _hold_git)

    code, _, err = _hold_main(
        capsys, hold_wt, "set", "--base", "main", "--gates-json", "[]"
    )
    assert code == 2
    assert "cannot resolve the cw-ci-evidence-hold.json git path" in err
    code, out, _ = _hold_main(capsys, hold_wt, "status")
    assert (code, json.loads(out)["state"]) == (0, "corrupt")
    code, _, err = _hold_main(capsys, hold_wt, "release")
    assert code == 1
    assert "cannot resolve the cw-ci-evidence-hold.json git path" in err


def test_ci_hold_release_in_process_unremovable_marker(
    hold_wt: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = _hold_marker(hold_wt)
    marker.mkdir()
    (marker / "keep").write_text("x", encoding="utf-8")

    code, out, err = _hold_main(capsys, hold_wt, "release")

    assert (code, out) == (1, "")
    assert err.startswith("ERROR: could not remove ")


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"branch": 5}, id="branch-not-a-string"),
        pytest.param({"gates": "lint"}, id="gates-not-a-list"),
        pytest.param({"head": 7}, id="head-not-a-string"),
        pytest.param({"head": "a" * 39}, id="short-head"),
    ],
)
def test_hold_state_corrupt_marker_shapes(
    hold_wt: Path, overrides: dict[str, object]
) -> None:
    _write_marker(hold_wt, **overrides)

    state = _mod._hold_state(hold_wt, _head(hold_wt))

    assert (state.state, state.evaluated, state.record) == ("corrupt", False, None)


def test_hold_state_unreadable_marker_is_corrupt(hold_wt: Path) -> None:
    _hold_marker(hold_wt).mkdir()

    assert _mod._hold_state(hold_wt, _head(hold_wt)).state == "corrupt"


def test_hold_state_without_a_target_head_stays_active(hold_wt: Path) -> None:
    _hold_set(hold_wt)

    state = _mod._hold_state(hold_wt, None)

    assert (state.state, state.evaluated) == ("active", False)
    assert state.enforced is True


def test_hold_state_stale_is_not_enforced(hold_wt: Path) -> None:
    _hold_set(hold_wt)
    git_in(hold_wt, "reset", "--hard", "HEAD~1")

    state = _mod._hold_state(hold_wt, _head(hold_wt))

    assert (state.state, state.evaluated, state.enforced) == ("stale", True, False)
    assert _mod._enforced_hold(hold_wt, _head(hold_wt)) is None
    assert _mod._enforced_hold(None, None) is None


def test_hold_downgrade_warning_needs_a_downgrade_and_a_repo(
    monkeypatch: pytest.MonkeyPatch, hold_wt: Path, tmp_path: Path
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)
    assert _mod._hold_downgrade_warning(downgraded=True) is None
    monkeypatch.chdir(hold_wt)
    assert _mod._hold_downgrade_warning(downgraded=False) is None
    assert _mod._hold_downgrade_warning(downgraded=True) is None
    _hold_set(hold_wt)
    warning = _mod._hold_downgrade_warning(downgraded=True)
    assert warning is not None
    assert warning.startswith(f"{_HOLD_STDERR_HEAD}{_head(hold_wt)[:8]} ")


def test_check_automerge_allowed_in_process_under_hold(
    monkeypatch: pytest.MonkeyPatch,
    hold_wt: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _hold_set(hold_wt)
    args = _mod.build_parser().parse_args(
        ["check-automerge-allowed", "--repo-path", str(hold_wt)]
    )

    assert _mod.cmd_check_automerge_allowed(args) == 1
    captured = capsys.readouterr()
    assert captured.out == "false\n"
    assert captured.err.startswith(f"{_HOLD_STDERR_HEAD}{_head(hold_wt)[:8]}")
    assert _UNDO in captured.err
    # No --repo-path: the cwd's toplevel decides; outside a repo there is no hold.
    monkeypatch.chdir(hold_wt)
    cwd_args = _mod.build_parser().parse_args(["check-automerge-allowed"])
    assert _mod.cmd_check_automerge_allowed(cwd_args) == 1
    capsys.readouterr()
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)
    assert _mod.cmd_check_automerge_allowed(cwd_args) == 0
    assert capsys.readouterr().out == "true\n"


def test_arm_automerge_in_process_under_hold_makes_no_gh_call(
    monkeypatch: pytest.MonkeyPatch,
    hold_wt: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _hold_set(hold_wt)
    head = _head(hold_wt)
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")

    def _no_gh(*_a: object, **_k: object) -> None:
        message = "a gh call was made under an enforced hold"
        raise AssertionError(message)

    monkeypatch.setattr(_mod, "arm_automerge", _no_gh)
    args = _mod.build_parser().parse_args(
        ["arm-automerge", _ARM_PR, "--repo-path", str(hold_wt), "--head-sha", head]
    )

    assert _mod.cmd_arm_automerge(args) == _mod.EXIT_ARM_DISALLOWED
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out["status"] == "skipped"
    assert out["detail"].startswith(f"{_HOLD_STDERR_HEAD}{head[:8]}{_HOLD_DETAIL_TAIL}")
    assert _UNDO in out["detail"]
    assert captured.err == out["detail"] + "\n"


@pytest.mark.parametrize("sub", ["set", "status", "release"])
def test_ci_hold_in_process_rejects_a_non_directory_repo_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], sub: str
) -> None:
    extra = ["--base", "main", "--gates-json", "[]"] if sub == "set" else []

    code, out, err = _hold_main(capsys, tmp_path / "missing", sub, *extra)

    assert (code, out) == (2, "")
    assert "--repo-path is not a directory" in err


def test_ci_hold_set_in_process_rejects_malformed_gate_entries(
    hold_wt: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _hold_main(
        capsys, hold_wt, "set", "--base", "main", "--gates-json", '[{"gate": "g"}]'
    )

    assert (code, err) == (
        2,
        "ERROR: --gates-json entries must be {gate: str, checks: [str]}\n",
    )


def test_hold_git_reads_a_timeout_as_cannot_say(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _slow(cmd: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, 30.0)

    monkeypatch.setattr(_mod, "_bounded", _slow)

    assert _mod._hold_git(tmp_path, "rev-parse", "HEAD") == ""


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("not json {", id="unparseable"),
        pytest.param("[]", id="not-an-object"),
        pytest.param('{"head": "%s"}' % ("a" * 40), id="missing-keys"),
        pytest.param("", id="empty-file"),
    ],
)
def test_hold_state_unparseable_or_incomplete_marker_is_corrupt(
    hold_wt: Path, text: str
) -> None:
    _hold_marker(hold_wt).write_text(text, encoding="utf-8")

    state = _mod._hold_state(hold_wt, _head(hold_wt))

    assert (state.state, state.evaluated, state.record) == ("corrupt", False, None)


def test_hold_state_other_branch_is_stale_even_when_ancestry_holds(
    hold_wt: Path,
) -> None:
    _hold_set(hold_wt)
    git_in(hold_wt, "switch", "-c", "other")

    state = _mod._hold_state(hold_wt, _head(hold_wt))

    assert (state.state, state.evaluated) == ("stale", True)


# --- arm-automerge conflict diagnosis (#3861) ----------------------------

_CONFLICT_VIEW = (
    '{"state":"OPEN","autoMergeRequest":null,"baseRefName":"epic/1",'
    '"mergeable":"CONFLICTING","mergeStateStatus":"DIRTY"}'
)
_CLEAN_VIEW = (
    '{"state":"OPEN","autoMergeRequest":null,"baseRefName":"epic/1",'
    '"mergeable":"MERGEABLE","mergeStateStatus":"CLEAN"}'
)
_PR_CONFLICTING_LITERAL = (
    "pr_conflicting: GitHub reports this PR as conflicting with origin/epic/1"
    " (mergeable=CONFLICTING, mergeStateStatus=DIRTY); the conflict, not branch"
    " protection, is the likely cause of the refusal. gh said: boom"
)


class _FakeDone:
    def __init__(self, returncode: int, stdout: str) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


class TestReadMergeability:
    """``_read_mergeability`` fails open: any unreadable view yields None."""

    def test_success_returns_the_three_fields(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            _mod, "_bounded", lambda *_a, **_k: _FakeDone(0, _CONFLICT_VIEW)
        )
        assert _mod._read_mergeability(7, tmp_path) == (
            "CONFLICTING",
            "DIRTY",
            "epic/1",
        )

    @pytest.mark.parametrize(
        "done",
        [
            _FakeDone(1, _CONFLICT_VIEW),
            _FakeDone(0, "not json"),
            _FakeDone(0, "[1, 2]"),
            _FakeDone(0, '{"mergeable": "CONFLICTING"}'),
        ],
    )
    def test_unreadable_view_is_none(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        done: _FakeDone,
    ) -> None:
        monkeypatch.setattr(_mod, "_bounded", lambda *_a, **_k: done)
        assert _mod._read_mergeability(7, tmp_path) is None

    @pytest.mark.parametrize(
        "error",
        [subprocess.TimeoutExpired(cmd="gh", timeout=1), OSError("no gh")],
    )
    def test_timeout_or_oserror_is_none(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        error: Exception,
    ) -> None:
        def _raise(*_a: object, **_k: object) -> None:
            raise error

        monkeypatch.setattr(_mod, "_bounded", _raise)
        assert _mod._read_mergeability(7, tmp_path) is None


class TestConflictDiagnosis:
    """``_conflict_diagnosis`` rewrites text only, and only when gh really refused."""

    def test_refusal_text_is_the_hedged_literal(self) -> None:
        text = _mod._conflict_refusal_text("CONFLICTING", "DIRTY", "epic/1", "boom")
        assert text == _PR_CONFLICTING_LITERAL
        assert "because of the conflict" not in text
        assert "not because of branch protection" not in text

    def test_refusal_text_is_capped_and_keeps_gh_stderr_tail(self) -> None:
        long_stderr = "x" * (_mod.GH_STDERR_LIMIT * 2)
        text = _mod._conflict_refusal_text(
            "CONFLICTING", "DIRTY", "epic/1", long_stderr
        )
        assert len(text) == _mod.GH_STDERR_LIMIT
        assert text.startswith(f"{_mod.PR_CONFLICTING_PREFIX}: ")

    def test_persistent_conflict_refusal_is_rewritten_status_unchanged(
        self, tmp_path: Path, arm_repo: Path
    ) -> None:
        fake_bin = stub_gh_arm(
            tmp_path, [(1, "boom", None)], initial_view=_CONFLICT_VIEW
        )

        result = _run_arm(arm_repo, fake_bin)

        assert result.returncode == 1
        out = json.loads(result.stdout)
        assert out["status"] == "failed"
        assert out["attempts"] == out["max_attempts"] == _mod.ARM_MAX_ATTEMPTS
        assert out["gh_exit_code"] == 1
        assert out["gh_stderr"].startswith(f"{_mod.PR_CONFLICTING_PREFIX}:")
        assert "epic/1" in out["gh_stderr"]
        assert "likely cause of the refusal" in out["gh_stderr"]
        assert out["gh_stderr"].endswith("gh said: boom")
        assert result.stderr.startswith(f"ERROR: {_mod.PR_CONFLICTING_PREFIX}:")
        assert _merge_count(fake_bin) == _mod.ARM_MAX_ATTEMPTS

    def test_mergeable_pr_keeps_gh_text(self, tmp_path: Path, arm_repo: Path) -> None:
        fake_bin = stub_gh_arm(
            tmp_path, [(1, _GRAPHQL_ERROR, None)], initial_view=_CLEAN_VIEW
        )

        result = _run_arm(arm_repo, fake_bin)

        out = json.loads(result.stdout)
        assert out["gh_stderr"] == _GRAPHQL_ERROR

    def test_default_branch_dirty_view_changes_text_only(
        self, tmp_path: Path, arm_repo: Path
    ) -> None:
        """A default-branch base keeps status, exit and attempts: text only."""
        dirty_view = _CONFLICT_VIEW.replace("epic/1", "main")
        clean_view = _CLEAN_VIEW.replace("epic/1", "main")
        (tmp_path / "dirty").mkdir()
        (tmp_path / "clean").mkdir()
        dirty_bin = stub_gh_arm(
            tmp_path / "dirty", [(1, "boom", None)], initial_view=dirty_view
        )
        clean_bin = stub_gh_arm(
            tmp_path / "clean", [(1, "boom", None)], initial_view=clean_view
        )

        dirty = _run_arm(arm_repo, dirty_bin)
        clean = _run_arm(arm_repo, clean_bin)

        dirty_out = json.loads(dirty.stdout)
        clean_out = json.loads(clean.stdout)
        assert clean_out["gh_stderr"] == "boom"
        assert dirty_out["gh_stderr"].startswith(f"{_mod.PR_CONFLICTING_PREFIX}:")
        assert "origin/main" in dirty_out["gh_stderr"]
        assert dirty_out["gh_stderr"].endswith("gh said: boom")
        assert dirty_out["detail"] == dirty_out["gh_stderr"]
        for key in ("status", "attempts", "max_attempts", "gh_exit_code"):
            assert dirty_out[key] == clean_out[key], key
        assert dirty.returncode == clean.returncode == 1
        assert _merge_count(dirty_bin) == _merge_count(clean_bin)

    def test_freeze_refusal_and_zero_attempts_make_no_view_call(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def _no_view(*_a: object, **_k: object) -> None:
            msg = "pr view must not run"
            raise AssertionError(msg)

        monkeypatch.setattr(_mod, "_bounded", _no_view)
        freeze = _mod.ArmResult(
            pr_number=7,
            max_attempts=4,
            status=_mod.ARM_STATUS_FAILED,
            attempts=0,
            gh_stderr=f"{_mod.MERGE_FREEZE_PREFIX}: frozen",
        )
        zero = _mod.ArmResult(
            pr_number=7, max_attempts=4, status=_mod.ARM_STATUS_FAILED, gh_exit_code=1
        )
        assert _mod._conflict_diagnosis(freeze, 7, tmp_path).gh_stderr.startswith(
            _mod.MERGE_FREEZE_PREFIX
        )
        assert _mod._conflict_diagnosis(zero, 7, tmp_path).gh_stderr == ""

    def test_armed_or_merged_or_exit_zero_makes_no_view_call(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def _no_view(*_a: object, **_k: object) -> None:
            msg = "pr view must not run"
            raise AssertionError(msg)

        monkeypatch.setattr(_mod, "_bounded", _no_view)
        armed = _mod.ArmResult(
            pr_number=7, max_attempts=4, status="armed", attempts=1, gh_exit_code=1
        )
        exit_zero = _mod.ArmResult(
            pr_number=7,
            max_attempts=4,
            status=_mod.ARM_STATUS_FAILED,
            attempts=1,
            gh_exit_code=0,
        )
        assert _mod._conflict_diagnosis(armed, 7, tmp_path).status == "armed"
        assert _mod._conflict_diagnosis(exit_zero, 7, tmp_path).gh_stderr == ""


class TestConflictDiagnosisRewrite:
    """In-process pins for the rewrite and freeze-return branches (#3861)."""

    def _failed(self, gh_stderr: str) -> object:
        return _mod.ArmResult(
            pr_number=7,
            max_attempts=4,
            status=_mod.ARM_STATUS_FAILED,
            attempts=4,
            gh_exit_code=1,
            gh_stderr=gh_stderr,
        )

    def test_conflicting_view_rewrites_text_and_detail(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            _mod, "_bounded", lambda *_a, **_k: _FakeDone(0, _CONFLICT_VIEW)
        )
        result = _mod._conflict_diagnosis(self._failed("boom"), 7, tmp_path)
        assert result.gh_stderr == _PR_CONFLICTING_LITERAL
        assert result.detail == _PR_CONFLICTING_LITERAL
        assert result.status == _mod.ARM_STATUS_FAILED
        assert result.attempts == 4

    def test_non_conflicting_view_keeps_gh_text(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            _mod, "_bounded", lambda *_a, **_k: _FakeDone(0, _CLEAN_VIEW)
        )
        result = _mod._conflict_diagnosis(self._failed("boom"), 7, tmp_path)
        assert result.gh_stderr == "boom"
        assert result.detail == ""

    def test_freeze_prefixed_text_is_never_rewritten(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            _mod, "_bounded", lambda *_a, **_k: _FakeDone(0, _CONFLICT_VIEW)
        )
        freeze = f"{_mod.MERGE_FREEZE_PREFIX}: frozen"
        result = _mod._conflict_diagnosis(self._failed(freeze), 7, tmp_path)
        assert result.gh_stderr == freeze


# --- monitor_dropped: a deliberate review-monitor drop is not a gap (#3940) ---

_DROPPED_KEY = "owner/repo#7"
_DROPPED_DETAIL = (
    f"PR {_DROPPED_KEY} was dropped from review-monitor on purpose; "
    "not a registration gap, do not re-register it"
)


def _monitor_status_run(
    monkeypatch: pytest.MonkeyPatch, state_stdout: str, *, status_rc: int = 0
) -> None:
    """Fake `gh repo view` and review_monitor's `status --json` for one check."""

    def _fake_run(
        cmd: list[str], check: bool = False, capture: bool = True
    ) -> subprocess.CompletedProcess[str]:
        if cmd[:1] == ["gh"]:
            return subprocess.CompletedProcess(cmd, 0, "owner/repo\n", "")
        return subprocess.CompletedProcess(cmd, status_rc, state_stdout, "boom")

    monkeypatch.setattr(_mod, "run", _fake_run)


def _check_monitor(required: bool) -> tuple[Any, Any]:
    summary = _mod.ShipSummary()
    summary.pr_number = 7
    return _mod.check_monitor_registered(summary, required=required), summary


@pytest.mark.parametrize("required", [True, False])
def test_dropped_pr_yields_a_passing_informational_monitor_dropped_check(
    monkeypatch: pytest.MonkeyPatch, required: bool
) -> None:
    state = {"monitored": {}, "completed": {_DROPPED_KEY: {"reason": "dropped"}}}
    _monitor_status_run(monkeypatch, json.dumps(state))

    check, summary = _check_monitor(required)

    assert (check.name, check.passed, check.required) == (
        "monitor_dropped",
        True,
        False,
    )
    assert check.detail == _DROPPED_DETAIL
    assert summary.monitor_registered is False


@pytest.mark.parametrize(
    "state",
    [
        {"monitored": {}, "completed": {_DROPPED_KEY: {"reason": "merged"}}},
        {"monitored": {}, "completed": {_DROPPED_KEY: "dropped"}},
        {"monitored": {}, "completed": ["dropped"]},
        {"monitored": {}, "completed": {"owner/repo#8": {"reason": "dropped"}}},
        {"monitored": {}},
    ],
)
def test_a_merged_or_malformed_completed_entry_still_fails_monitor_registered(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, object]
) -> None:
    _monitor_status_run(monkeypatch, json.dumps(state))

    check, _summary = _check_monitor(required=True)

    assert (check.name, check.passed, check.required) == (
        "monitor-registered",
        False,
        True,
    )
    assert check.detail == f"PR {_DROPPED_KEY} not found in monitored state"


def test_a_failing_status_still_fails_monitor_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _monitor_status_run(monkeypatch, "", status_rc=1)

    check, _summary = _check_monitor(required=True)

    assert (check.name, check.passed) == ("monitor-registered", False)
    assert "status returned 1" in check.detail


@pytest.mark.parametrize("require_monitor", [True, False])
def test_cmd_verify_treats_a_dropped_pr_as_ok(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    require_monitor: bool,
) -> None:
    exit_code, payload = _run_verify_with_pr(
        monkeypatch,
        tmp_path,
        capsys,
        state="OPEN",
        auto_merge_request={"mergeMethod": "SQUASH"},
        extra_args=("--require-monitor",) if require_monitor else (),
        monitor_state={
            "monitored": {},
            "completed": {"owner/repo#42": {"reason": "dropped"}},
        },
    )

    assert exit_code == 0
    assert payload["status"] == "ok"
    assert payload["monitor_registered"] is False
    checks = payload["checks"]
    assert isinstance(checks, list)
    assert "monitor-registered" not in [c["name"] for c in checks]
    dropped = _find_check(payload, "monitor_dropped")
    assert (dropped["passed"], dropped["required"]) == (True, False)


def test_markdown_monitor_line_reads_dropped_when_the_check_is_present() -> None:
    summary = _mod.ShipSummary(pr_number=7)
    summary.checks.append(
        _mod.CheckResult("monitor_dropped", True, _DROPPED_DETAIL, required=False)
    )

    markdown = _mod.render_markdown(summary)

    assert "- **Monitor:** dropped (deliberately excluded)\n" in markdown
    assert "not registered" not in markdown


def test_markdown_monitor_line_is_unchanged_without_the_dropped_check() -> None:
    plain = _mod.render_markdown(_mod.ShipSummary(pr_number=7))
    registered = _mod.render_markdown(
        _mod.ShipSummary(pr_number=7, monitor_registered=True)
    )

    assert "- **Monitor:** not registered\n" in plain
    assert "- **Monitor:** registered\n" in registered


def test_monitor_dropped_reason_matches_review_monitor_constant() -> None:
    """The script keeps its own literal; pin it to review_monitor's source."""
    assert rm_helpers.get("DROPPED_REASON") == _mod.MONITOR_DROPPED_REASON


def test_verify_reads_a_drop_through_the_real_review_monitor_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """End to end over the real `review_monitor.py status --repo X --json`."""
    state_dir = tmp_path / "monitor-state"
    state_dir.mkdir()
    (state_dir / "owner--repo.json").write_text(
        json.dumps(
            {
                "monitored": {},
                "completed": {
                    _DROPPED_KEY: {"reason": "dropped", "repo": "owner/repo"}
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GLOBAL_CLAUDE_REVIEW_MONITOR_DIR", str(state_dir))
    real_run: Callable[..., subprocess.CompletedProcess[str]] = _mod.run

    def _run(
        cmd: list[str], check: bool = False, capture: bool = True
    ) -> subprocess.CompletedProcess[str]:
        if cmd[:1] == ["gh"]:
            return subprocess.CompletedProcess(cmd, 0, "owner/repo\n", "")
        return real_run(cmd, check, capture)

    monkeypatch.setattr(_mod, "run", _run)

    check, _summary = _check_monitor(required=True)

    assert (check.name, check.passed) == ("monitor_dropped", True)


def test_local_secret_patterns_match_cw_text() -> None:
    """The standalone script's redactor copy is pinned to ``cw._text`` (#4043)."""
    from cw._text import _SECRET_PATTERNS as CW_PATTERNS

    mod = _load_module()
    assert [p.pattern for p in mod._SECRET_PATTERNS] == [p.pattern for p in CW_PATTERNS]
    assert [p.flags for p in mod._SECRET_PATTERNS] == [p.flags for p in CW_PATTERNS]


def test_cap_gh_stderr_redacts_before_the_cut() -> None:
    """A token straddling ``GH_STDERR_LIMIT`` leaves no fragment (#4043)."""
    mod = _load_module()
    token = "ghp_" + "a" * 36
    out = mod._cap_gh_stderr("x" * (mod.GH_STDERR_LIMIT - 20) + token)
    assert "aaaa" not in out
    assert "<redacted>" in out


class TestGhStderrRedactedAtEveryCallSite:
    """Each real ``gh_stderr`` cut redacts before it cuts (#4043).

    The straddling text starts a token 20 characters before ``GH_STDERR_LIMIT``,
    so a cut-then-redact site leaves a ``ghp_`` + 16-character fragment that no
    pattern matches. The script is standalone, so no cw redactor is on any path.
    """

    _TOKEN = "ghp_" + "a" * 36

    def _straddling(self, head: str = "") -> str:
        limit: int = _mod.GH_STDERR_LIMIT
        return head + "x" * (limit - len(head) - 20) + self._TOKEN

    def _assert_redacted(self, text: str) -> None:
        assert "aaaa" not in text
        assert "<redacted>" in text
        assert len(text) <= _mod.GH_STDERR_LIMIT

    def test_arm_automerge_merge_stderr(self, monkeypatch: pytest.MonkeyPatch) -> None:
        merge = _cp(returncode=1, stderr=self._straddling())
        _patch_run(monkeypatch, _always_failing_gh(merge))

        result = _mod.arm_automerge(
            42, head_sha=_SHA, attempts=1, backoff_seconds=0.0, sleep=lambda _s: None
        )

        self._assert_redacted(result.gh_stderr)

    def test_finish_failed_read_back_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        read_error = self._straddling()

        def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["gh", "pr", "merge"]:
                return _cp()
            return _cp(returncode=1, stderr=read_error)

        _patch_run(monkeypatch, _handler)

        result = _mod.arm_automerge(
            42, head_sha=_SHA, attempts=1, backoff_seconds=0.0, sleep=lambda _s: None
        )

        assert result.gh_exit_code == 0
        assert "read-back failed" in result.detail
        self._assert_redacted(result.gh_stderr)

    def test_mark_ready_flip_stderr(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _handler(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["gh", "pr", "ready"]:
                return _cp(returncode=1, stderr=self._straddling())
            return _cp(stdout='{"isDraft": true}')

        _patch_run(monkeypatch, _handler)

        result = _mod.mark_ready(42)

        assert result.flipped is True
        self._assert_redacted(result.gh_stderr)

    def test_mark_ready_unreadable_is_draft_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_run(
            monkeypatch, lambda _cmd: _cp(returncode=1, stderr=self._straddling())
        )

        result = _mod.mark_ready(42)

        assert result.flipped is False
        self._assert_redacted(result.gh_stderr)

    def test_base_refusal_unreadable_base(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        head = f"{_mod.BASE_UNREADABLE_PREFIX}: PR #7 base could not be read ("
        reason = "x" * (_mod.GH_STDERR_LIMIT - len(head) - 20) + self._TOKEN
        monkeypatch.setattr(_mod, "_read_base_ref", lambda _n, _p: ("", reason))
        args = argparse.Namespace(pr_number=7, attempts=1, expect_base="main")

        refusal = _mod._base_refusal(args, tmp_path)

        assert refusal is not None
        assert refusal.gh_stderr.startswith(_mod.BASE_UNREADABLE_PREFIX)
        self._assert_redacted(refusal.gh_stderr)

    def test_base_refusal_result_is_redacted_directly(self) -> None:
        args = argparse.Namespace(pr_number=7, attempts=1)

        refusal = _mod._base_refusal_result(
            args,
            _mod.BASE_MISMATCH_PREFIX,
            self._straddling(f"{_mod.BASE_MISMATCH_PREFIX}: "),
        )

        self._assert_redacted(refusal.gh_stderr)

    def test_ui_evidence_refusal(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(_mod, "_git_toplevel", lambda _p: tmp_path)
        monkeypatch.setattr(
            _mod.ui_evidence,
            "hold_reason",
            lambda *_a, **_k: self._straddling("ui_evidence_missing: "),
        )
        args = argparse.Namespace(pr_number=7, attempts=1, require_ui_evidence=tmp_path)

        refusal = _mod._ui_evidence_refusal(args, tmp_path)

        assert refusal is not None
        self._assert_redacted(refusal.gh_stderr)


class TestRefusalPrefixSurvivesWithholding:
    """A secret-shaped cause never takes the routing prefix with it (#4043)."""

    _CAUSE = "error validating token: synthetic-pw"

    @pytest.mark.parametrize(
        "prefix",
        [_mod.BASE_UNREADABLE_PREFIX, _mod.BASE_MISMATCH_PREFIX],
    )
    def test_base_refusal_result(self, prefix: str) -> None:
        args = argparse.Namespace(pr_number=7, attempts=1)

        refusal = _mod._base_refusal_result(
            args, prefix, f"{prefix}: PR #7 ({self._CAUSE}); not arming"
        )

        assert refusal.gh_stderr.startswith(f"{prefix}: ")
        assert "synthetic-pw" not in refusal.gh_stderr
        assert _mod.WITHHELD_LINE in refusal.gh_stderr

    @pytest.mark.parametrize(
        "prefix", [_mod.ui_evidence.UNREADABLE, _mod.ui_evidence.MISSING]
    )
    def test_ui_evidence_refusal(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prefix: str
    ) -> None:
        monkeypatch.setattr(_mod, "_git_toplevel", lambda _p: tmp_path)
        monkeypatch.setattr(
            _mod.ui_evidence,
            "hold_reason",
            lambda *_a, **_k: f"{prefix}: PR #7: {self._CAUSE}; not arming",
        )
        args = argparse.Namespace(pr_number=7, attempts=1, require_ui_evidence=tmp_path)

        refusal = _mod._ui_evidence_refusal(args, tmp_path)

        assert refusal is not None
        assert refusal.gh_stderr.startswith(f"{prefix}: ")
        assert "synthetic-pw" not in refusal.gh_stderr
        assert _mod.WITHHELD_LINE in refusal.gh_stderr


# --- next-line withholding and redact-before-cut (#4043 review) -------------

_LEAK_TOKEN = "ghp_" + "a" * 36


def _freeze_stdout(tag: str) -> str:
    return json.dumps(
        {"ok": False, "violations": [{"tag": tag, "kind": "k", "detail": ""}]}
    )


def test_freeze_row_secret_straddling_the_head_cap_leaves_no_fragment() -> None:
    # The row's token starts 20 characters before the head cap. The rows are
    # redacted before the slice, so the cut lands after the placeholder, not in it.
    empty = _mod._refusal_text(_freeze_stdout(""), "main")
    assert empty is not None
    fixed = len(empty) - len(" ()")
    available = _mod.GH_STDERR_LIMIT - fixed
    tag = "x" * (available - 20) + _LEAK_TOKEN + "y" * 300
    out = _mod._refusal_text(_freeze_stdout(tag), "main")
    assert out is not None
    assert len(out) <= _mod.GH_STDERR_LIMIT
    assert "aaaa" not in out
    assert "ghp" not in out
    assert "<redacted>" in out


def test_freeze_row_spaced_assignment_is_withheld() -> None:
    # `redact` alone misses the spaced form, and a freeze refusal goes straight
    # to `ArmResult.gh_stderr`, so only the row's withholding removes it.
    out = _mod._refusal_text(_freeze_stdout("password = synthetic-pw"), "main")
    assert out is not None
    assert "synthetic-pw" not in out
    assert _mod.WITHHELD_LINE in out
    assert out.startswith(_mod.MERGE_FREEZE_PREFIX)


def test_cap_gh_stderr_withholds_a_next_line_value_before_the_cut() -> None:
    out = _mod._cap_gh_stderr("token:\nalpha beta gamma")
    assert "beta" not in out
    assert "gamma" not in out
    assert _mod.WITHHELD_LINE in out


def test_cap_gh_stderr_withholds_a_spaced_assignment() -> None:
    out = _mod._cap_gh_stderr("password = synthetic-pw")
    assert "synthetic" not in out
    assert out == _mod.WITHHELD_LINE


def test_cap_gh_stderr_straddling_token_leaves_no_fragment() -> None:
    text = "x" * (_mod.GH_STDERR_LIMIT - 20) + _LEAK_TOKEN
    out = _mod._cap_gh_stderr(text)
    assert "aaaa" not in out
    assert "<redacted>" in out
    assert len(out) <= _mod.GH_STDERR_LIMIT


# A marker whose value is itself a marker: the withholding has to carry on.
_CHAINED_MARKER_CASE = pytest.param(
    "token:\npassword =\n" + NEXT_LINE_VALUE, id="chained-markers"
)


@pytest.mark.parametrize("text", [*NEXT_LINE_SECRET_CASES, _CHAINED_MARKER_CASE])
def test_cap_gh_stderr_drops_every_next_line_value(text: str) -> None:
    # Absence, not parity: parity passes if both copies regress together.
    assert NEXT_LINE_VALUE not in _mod._cap_gh_stderr(text)


@pytest.mark.parametrize(
    "text",
    [
        *NEXT_LINE_SECRET_CASES,
        _CHAINED_MARKER_CASE,
        "token:\nalpha beta gamma",
        "password = synthetic-pw",
        "run: password=abc\nnext line",
        "Error:\nvalue",
        "token = abc\nnext line",
        "token=QUJD==\nnext diagnostic line",
        "x_token: str = abc\nnext",
        "token =\n\n  val\nnext",
        "ok line\nno secret here",
        "AKIA" + "ABCDEFGHIJKLMNOP",
    ],
)
def test_script_withholding_matches_cw_text_scanner(text: str) -> None:
    """Pins the local copy of cw._text's scanner against the shared one (#4043)."""
    from cw._text import WITHHELD, withhold_secret_lines

    assert _mod.WITHHELD_LINE == WITHHELD
    assert _mod._withhold_secret_lines(text) == withhold_secret_lines(text)


def test_script_withholding_scan_is_linear_on_adversarial_input() -> None:
    line = "my_secret_token_" * 3000 + " no operator"
    # CPU time, not wall clock (#4045, #4462).
    run_within_cpu_budget(lambda: _mod._withhold_secret_lines(line), ceiling_s=0.5)


def test_cap_gh_stderr_withholds_escaped_json_before_cut() -> None:
    text = r"{\"password\": \"" + "X" * _mod.GH_STDERR_LIMIT + r"\"}"
    assert _mod._cap_gh_stderr(text) == _mod.WITHHELD_LINE


# --- no-arm marker: a person's run withholds auto-merge for one branch ---


def _no_arm(
    capsys: pytest.CaptureFixture[str], repo: Path, sub: str, *extra: str
) -> tuple[int, dict[str, object], str]:
    code = _mod.main(["no-arm", sub, *extra, "--repo-path", str(repo)])
    captured = capsys.readouterr()
    return code, json.loads(captured.out) if captured.out else {}, captured.err


def _head_view(branch: str, *, armed: bool = False) -> str:
    """The ``gh pr view`` JSON of an open PR whose head is *branch*."""
    merge = {"mergeMethod": "SQUASH"} if armed else None
    return json.dumps(
        {
            "state": "OPEN",
            "autoMergeRequest": merge,
            "baseRefName": "main",
            "headRefName": branch,
        }
    )


def _arm_pr_from(
    repo: Path, tmp_path: Path, branch: str, label: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Arm a PR headed by *branch*, with *repo* as ``--repo-path``."""
    root = tmp_path / label
    root.mkdir()
    fake_bin = stub_gh_arm(
        root,
        [(0, "", _head_view(branch, armed=True))],
        initial_view=_head_view(branch),
    )
    return _run_arm(repo, fake_bin, head_sha=_head(repo)), fake_bin


def _assert_not_armed(
    result: subprocess.CompletedProcess[str], fake_bin: Path, branch: str
) -> None:
    assert result.returncode == 3, result.stderr
    out = json.loads(result.stdout)
    assert (out["status"], out["attempts"]) == ("skipped", 0)
    for text in (out["detail"], result.stderr):
        assert f"no-arm marker for branch {branch}" in text
        assert "no-arm release" in text
    assert _merge_calls(fake_bin) == []


def test_no_arm_round_trip(
    hold_wt: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    unmarked = {"branch": "feat", "marked": False}
    assert _no_arm(capsys, hold_wt, "status")[:2] == (0, unmarked)
    assert _no_arm(capsys, hold_wt, "set")[:2] == (
        0,
        {"branch": "feat", "marked": True},
    )
    assert _no_arm(capsys, hold_wt, "set")[0] == 0
    assert _no_arm(capsys, hold_wt, "status")[1]["marked"] is True
    assert git_in(hold_wt, "status", "--porcelain") == ""

    allowed = _run_check_allowed(hold_wt)
    assert (allowed.stdout.strip(), allowed.returncode) == ("false", 1)
    assert "no-arm marker for branch feat" in allowed.stderr
    assert "no-arm release" in allowed.stderr
    assert "pr.auto_merge: false" not in allowed.stderr
    _assert_not_armed(*_arm_pr_from(hold_wt, tmp_path, "feat", "gh"), "feat")

    assert _no_arm(capsys, hold_wt, "release")[:2] == (0, unmarked)
    assert _no_arm(capsys, hold_wt, "release")[0] == 0
    _assert_arms(hold_wt, tmp_path, _head(hold_wt))


def test_no_arm_survives_ci_hold_release(
    hold_wt: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_arm(capsys, hold_wt, "set")
    _hold_set(hold_wt)
    assert _hold(hold_wt, "release").returncode == 0
    assert _no_arm(capsys, hold_wt, "status")[1]["marked"] is True
    assert _run_check_allowed(hold_wt).returncode == 1


def test_no_arm_is_per_branch(
    arm_repo: Path, hold_wt: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_arm(capsys, hold_wt, "set")
    assert _run_check_allowed(arm_repo).returncode == 0
    result, fake_bin = _arm_pr_from(arm_repo, tmp_path, "main", "gh")
    assert result.returncode == 0, result.stderr
    assert len(_merge_calls(fake_bin)) == 1


def test_no_arm_slash_branches_do_not_collide(
    arm_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_arm(capsys, arm_repo, "set", "--branch", "dev/1")
    for other in ("dev", "dev%2F1", "dev/1/x"):
        status = _no_arm(capsys, arm_repo, "status", "--branch", other)[1]
        assert status == {"branch": other, "marked": False}


def test_no_arm_outlives_the_worktree_and_releases_by_branch(
    arm_repo: Path, hold_wt: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_arm(capsys, hold_wt, "set")
    git_in(arm_repo, "worktree", "remove", str(hold_wt))
    _assert_not_armed(*_arm_pr_from(arm_repo, tmp_path, "feat", "gh"), "feat")
    _no_arm(capsys, arm_repo, "release", "--branch", "feat")
    result, _ = _arm_pr_from(arm_repo, tmp_path, "feat", "gh_released")
    assert result.returncode == 0, result.stderr


def test_no_arm_applies_to_a_sibling_checkout_of_the_branch(
    arm_repo: Path, hold_wt: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_arm(capsys, hold_wt, "set")
    sibling = tmp_path / "sibling"
    git_in(arm_repo, "worktree", "add", "--force", str(sibling), "feat")
    assert _run_check_allowed(sibling).returncode == 1


def test_no_arm_from_a_detached_tree_follows_the_pr_head(
    arm_repo: Path, hold_wt: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_arm(capsys, hold_wt, "set")
    scratch = tmp_path / "scratch"
    git_in(arm_repo, "worktree", "add", "--detach", str(scratch), "feat")
    assert _run_check_allowed(scratch).returncode == 0
    _assert_not_armed(*_arm_pr_from(scratch, tmp_path, "feat", "gh"), "feat")
    result, _ = _arm_pr_from(scratch, tmp_path, "other", "gh_other")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("view", ["{}", "not json"])
def test_no_arm_unreadable_pr_head_refuses_while_a_marker_exists(
    arm_repo: Path,
    hold_wt: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    view: str,
) -> None:
    _no_arm(capsys, hold_wt, "set")
    fake_bin = stub_gh_arm(tmp_path, [(0, "", ARM_VIEW_ARMED)], initial_view=view)
    result = _run_arm(arm_repo, fake_bin)
    assert result.returncode == 1
    out = json.loads(result.stdout)
    assert out["attempts"] == 0
    assert out["gh_stderr"].startswith("pr_head_unreadable: ")
    assert result.stderr.startswith("ERROR: pr_head_unreadable: ")
    assert _merge_calls(fake_bin) == []


def test_arm_reads_no_pr_head_without_a_marker(arm_repo: Path, tmp_path: Path) -> None:
    fake_bin = _fake_gh(tmp_path, "gh")
    assert _run_arm(arm_repo, fake_bin).returncode == 0
    assert not [c for c in gh_calls(fake_bin) if "headRefName" in c]


def test_no_arm_in_process_arm_paths(
    arm_repo: Path,
    hold_wt: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-process twins of the arm cases (a subprocess leaves coverage blind)."""
    _no_arm(capsys, hold_wt, "set")
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")
    argv = ["arm-automerge", _ARM_PR, "--head-sha", _SHA, "--backoff-seconds", "0"]
    argv += ["--attempts", "2", "--repo-path", str(arm_repo)]
    real = _mod._bounded
    replies: list[subprocess.CompletedProcess[str] | OSError] = []

    def _bounded(cmd: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        if cmd[0] != "gh":
            done: subprocess.CompletedProcess[str] = real(cmd, cwd=cwd)
            return done
        reply = replies.pop(0)
        if isinstance(reply, OSError):
            raise reply
        return reply

    monkeypatch.setattr(_mod, "_bounded", _bounded)
    failed = subprocess.CompletedProcess(["gh"], 1, "", "HTTP 502")
    marked = subprocess.CompletedProcess(["gh"], 0, _head_view("feat"), "")

    replies[:] = [failed, marked]
    assert _mod.main(argv) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "skipped"

    replies[:] = [failed, OSError("boom")]
    assert _mod.main(argv) == 1
    assert "pr_head_unreadable: " in capsys.readouterr().err
    assert replies == []


def test_no_arm_check_in_process(
    hold_wt: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_arm(capsys, hold_wt, "set")
    argv = ["check-automerge-allowed", "--repo-path", str(hold_wt)]
    assert _mod.main(argv) == 1
    captured = capsys.readouterr()
    assert captured.out == "false\n"
    assert "no-arm marker for branch feat" in captured.err


def test_no_arm_verify_downgrades_with_its_own_warning(
    monkeypatch: pytest.MonkeyPatch, hold_wt: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_arm(capsys, hold_wt, "set")
    payload = _verify_without_pr(
        monkeypatch, hold_wt, capsys, "--require-automerge", "--require-monitor"
    )
    assert _find_check(payload, "automerge-enabled")["required"] is False
    assert _find_check(payload, "monitor-registered")["required"] is False
    warnings = _downgrade_warnings(payload)
    assert len(warnings) == 1
    assert warnings[0].startswith("no-arm marker for branch feat")


@pytest.mark.parametrize(("branch", "required"), [("feat", False), ("other", True)])
def test_no_arm_verify_follows_the_pr_branch_not_the_checkout(
    monkeypatch: pytest.MonkeyPatch,
    arm_repo: Path,
    hold_wt: Path,
    capsys: pytest.CaptureFixture[str],
    branch: str,
    required: bool,
) -> None:
    _no_arm(capsys, hold_wt, "set")
    payload = _verify_without_pr(
        monkeypatch, arm_repo, capsys, "--require-automerge", "--branch", branch
    )
    assert _find_check(payload, "automerge-enabled")["required"] is required


def test_no_arm_verify_hold_warning_keeps_precedence(
    monkeypatch: pytest.MonkeyPatch, hold_wt: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_arm(capsys, hold_wt, "set")
    _hold_set(hold_wt)
    payload = _verify_without_pr(monkeypatch, hold_wt, capsys, "--require-automerge")
    assert _downgrade_warnings(payload)[0].startswith("ci-evidence hold active")


def test_no_arm_command_errors(
    arm_repo: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert _no_arm(capsys, plain, "status")[0] == 2

    git_in(arm_repo, "checkout", "--detach")
    code, _, err = _no_arm(capsys, arm_repo, "set")
    assert code == 2
    assert "detached" in err

    # A directory where the marker belongs: present, and not removable as a file.
    marker_dir = arm_repo / ".git" / "cw-no-arm"
    (marker_dir / "feat").mkdir(parents=True)
    code, _, err = _no_arm(capsys, arm_repo, "release", "--branch", "feat")
    assert code == 1
    assert "could not remove" in err
    (marker_dir / "feat").rmdir()
    marker_dir.rmdir()
    marker_dir.write_text("a file")
    code, _, err = _no_arm(capsys, arm_repo, "set", "--branch", "feat")
    assert code == 1
    assert "could not write" in err

    monkeypatch.setattr(_mod, "_no_arm_dir", lambda _repo: None)
    for sub in ("set", "release"):
        code, _, err = _no_arm(capsys, arm_repo, sub, "--branch", "feat")
        assert code == 1
        assert "cannot resolve" in err


def test_no_arm_unresolvable_or_unreadable_marker_counts_as_marked(
    arm_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Path.lstat

    def _denied(self: Path) -> os.stat_result:
        if "cw-no-arm" in self.parts:
            raise PermissionError
        return real(self)

    monkeypatch.setattr(Path, "lstat", _denied)
    assert _mod._no_arm_marked(arm_repo, "main") is True
    monkeypatch.undo()
    monkeypatch.setattr(_mod, "_no_arm_dir", lambda _repo: None)
    assert _mod._no_arm_marked(arm_repo, "main") is True
    assert _mod._any_no_arm_marker(arm_repo) is True
    assert _mod._no_arm_marked(tmp_path, "main") is False


def test_any_no_arm_marker_fails_closed_on_an_unlistable_directory(
    arm_repo: Path,
) -> None:
    assert _mod._any_no_arm_marker(arm_repo) is False
    (arm_repo / ".git" / "cw-no-arm").write_text("a file")
    assert _mod._any_no_arm_marker(arm_repo) is True
