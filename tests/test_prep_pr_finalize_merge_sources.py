"""Tests for where ``prep_pr_finalize.py`` reads ``pr.auto_merge`` from (#4419).

The worktree's own config, the main checkout's copy and the copy committed on the
PR's base ref all count, and any explicit ``false`` wins, so a branch can tighten
the setting but not loosen it. Real git throughout; ``gh`` is a recording shim on
``PATH``, which every script child inherits.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import CliRunner

from cw.cli import main
from tests import _git_sandbox
from tests._shared.cli_preflight import _write_project_config_yaml
from tests._shared.git_repos import add_bare_origin, git_in
from tests._tool_fakes import ARM_VIEW_ARMED, gh_calls, stub_gh_arm
from tests.test_prep_pr_finalize import (
    _ARM_PR,
    _SCRIPT,
    _SEAM_DISALLOWED_DETAIL,
    _mod,
    _python,
    _run_arm,
    _run_check_allowed,
)

FALSE = "pr:\n  auto_merge: false\n"
TRUE = "pr:\n  auto_merge: true\n"
KEYLESS = "pr:\n  tool: gh\n"
BROKEN_WITH_KEY = "pr:\n  auto_merge: [false\n  unterminated"
BROKEN_KEYLESS = "pr:\n  tool: [gh\n  unterminated"
CONFIG = ".claude/project-config.yaml"
SET_HEAD_INFO = (
    "info: default branch not determined (no PR for this checkout); "
    "to set it: git remote set-head origin -a\n"
)
Result = subprocess.CompletedProcess[str]


def _view(base: str = "main", state: str = "OPEN") -> str:
    return json.dumps({"state": state, "autoMergeRequest": None, "baseRefName": base})


def _commit_config(repo: Path, content: str, message: str = "config") -> None:
    _write_project_config_yaml(repo, content)
    git_in(repo, "add", CONFIG)
    git_in(repo, "commit", "-m", message)


@pytest.fixture
def main_repo(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> Path:
    """A main checkout with every inherited ``GIT_*`` var removed, no remote yet."""
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
    return make_git_repo("main-checkout")


@pytest.fixture
def gh_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A ``gh`` whose PR is open on ``main`` and arms on the first merge call."""
    return _install_gh(tmp_path, monkeypatch, _view())


def _install_gh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial_view: str
) -> Path:
    fake_bin = stub_gh_arm(
        tmp_path, [(0, "", ARM_VIEW_ARMED)], initial_view=initial_view
    )
    monkeypatch.setenv("PATH", f"{fake_bin}:/usr/bin:/bin")
    return fake_bin


def _publish(repo: Path, *, head: str | None = None) -> Path:
    """Push *repo* to a bare origin; ``origin/HEAD`` is unset unless *head*."""
    origin = add_bare_origin(repo)
    if head is None:
        _git_sandbox.run(
            "symbolic-ref",
            "--delete",
            "refs/remotes/origin/HEAD",
            cwd=repo,
            check=False,
        )
    else:
        git_in(
            repo,
            "symbolic-ref",
            "refs/remotes/origin/HEAD",
            f"refs/remotes/origin/{head}",
        )
    return origin


def _worktree(repo: Path, start: str = "origin/main") -> Path:
    path = repo.parent / "wt"
    git_in(repo, "worktree", "add", "-b", "feature", str(path), start)
    return path


def _run_merge_check(
    repo: Path | None, *args: str, cwd: Path | None = None, no_site: bool = False
) -> Result:
    repo_args = ["--repo-path", str(repo)] if repo is not None else []
    return subprocess.run(
        [*_python(no_site), str(_SCRIPT), "check-merge-allowed", *repo_args, *args],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
    )


def _merges(fake_bin: Path) -> list[list[str]]:
    return [call for call in gh_calls(fake_bin) if call[:2] == ["pr", "merge"]]


# --- a branch cannot loosen the setting ----------------------------------------


@pytest.mark.parametrize(
    "branch", [pytest.param(TRUE, id="true"), KEYLESS, pytest.param(None, id="gone")]
)
def test_branch_cannot_loosen_base_ref_false(
    main_repo: Path, gh_bin: Path, branch: str | None
) -> None:
    _commit_config(main_repo, FALSE)
    _publish(main_repo)
    wt = _worktree(main_repo)
    # The main checkout moves off the config, so only the base ref carries it.
    git_in(main_repo, "rm", "-q", CONFIG)
    if branch is None:
        git_in(wt, "rm", "-q", CONFIG)
        git_in(wt, "commit", "-m", "drop config")
    else:
        _commit_config(wt, branch)

    check = _run_check_allowed(wt)
    arm = _run_arm(wt, gh_bin)

    source = f"pr.auto_merge: false declared in origin/main:{CONFIG}"
    assert (check.returncode, check.stdout) == (1, "false\n")
    assert source in check.stderr
    assert arm.returncode == _mod.EXIT_ARM_DISALLOWED
    out = json.loads(arm.stdout)
    assert out["status"] == "skipped"
    assert source in out["detail"]
    assert "no gh pr merge call was made" in out["detail"]
    assert source in arm.stderr
    assert _merges(gh_bin) == []


def test_base_ref_true_does_not_override_branch_false(
    main_repo: Path, gh_bin: Path
) -> None:
    _commit_config(main_repo, TRUE)
    _publish(main_repo)
    wt = _worktree(main_repo)
    _write_project_config_yaml(wt, FALSE)

    check = _run_check_allowed(wt)

    assert check.returncode == 1
    assert "declared in worktree config" in check.stderr
    assert _run_arm(wt, gh_bin).returncode == _mod.EXIT_ARM_DISALLOWED


def test_branch_false_skip_detail_unchanged(main_repo: Path, gh_bin: Path) -> None:
    _publish(main_repo)
    wt = _worktree(main_repo)
    _write_project_config_yaml(wt, FALSE)

    arm = _run_arm(wt, gh_bin)

    assert arm.returncode == _mod.EXIT_ARM_DISALLOWED
    assert json.loads(arm.stdout)["detail"] == _SEAM_DISALLOWED_DETAIL
    assert arm.stderr == ""


# --- check-merge-allowed --------------------------------------------------------


@pytest.mark.usefixtures("tmp_config_dir")
def test_new_setup_first_pr_is_left_unarmed(main_repo: Path, gh_bin: Path) -> None:
    """The ADR-0026 invariant, end to end: what `cw init` writes, uncommitted, holds."""
    _publish(main_repo)
    init = CliRunner().invoke(
        main, ["init", "proj", "--path", str(main_repo), "--no-onboarding"]
    )
    assert init.exit_code == 0, init.output
    wt = _worktree(main_repo)
    assert not (wt / CONFIG).exists()

    result = _run_arm(wt, gh_bin)

    assert result.returncode == 3, result.stderr
    assert _merges(gh_bin) == []


def test_merge_check_from_linked_worktree_sees_main_checkout_false(
    main_repo: Path, gh_bin: Path
) -> None:
    _publish(main_repo)
    wt = _worktree(main_repo)
    _write_project_config_yaml(main_repo, FALSE)

    result = _run_merge_check(wt, "--pr", _ARM_PR, cwd=wt)

    assert (result.returncode, result.stdout) == (1, "false\n")
    assert f"declared in {main_repo.resolve() / CONFIG}" in result.stderr
    assert gh_calls(gh_bin) == []


@pytest.mark.parametrize("branch", [KEYLESS, pytest.param(None, id="file-removed")])
def test_merge_check_when_branch_deleted_the_line(
    main_repo: Path, gh_bin: Path, branch: str | None
) -> None:
    del gh_bin
    _commit_config(main_repo, FALSE)
    _publish(main_repo)
    git_in(main_repo, "checkout", "-b", "feature")
    if branch is None:
        git_in(main_repo, "rm", "-q", CONFIG)
        git_in(main_repo, "commit", "-m", "drop config")
    else:
        _commit_config(main_repo, branch)

    result = _run_merge_check(main_repo, "--pr", _ARM_PR)

    assert (result.returncode, result.stdout) == (1, "false\n")
    assert f"origin/main:{CONFIG}" in result.stderr


def test_merge_check_ignores_the_given_worktree_file(
    main_repo: Path, gh_bin: Path
) -> None:
    del gh_bin
    _publish(main_repo)
    wt = _worktree(main_repo)
    _write_project_config_yaml(wt, FALSE)
    only_worktree = _run_merge_check(wt, "--pr", _ARM_PR)
    assert (only_worktree.returncode, only_worktree.stdout) == (0, "true\n")

    _write_project_config_yaml(wt, TRUE)
    _write_project_config_yaml(main_repo, FALSE)
    assert _run_merge_check(wt, "--pr", _ARM_PR).returncode == 1


def test_merge_check_requires_repo_path(main_repo: Path) -> None:
    result = _run_merge_check(None, "--no-pr", cwd=main_repo)
    assert (result.returncode, result.stdout) == (2, "")
    assert "--repo-path" in result.stderr


@pytest.mark.parametrize("flags", [[], ["--pr", _ARM_PR, "--no-pr"]])
def test_merge_check_requires_pr_or_no_pr(main_repo: Path, flags: list[str]) -> None:
    result = _run_merge_check(main_repo, *flags)
    assert (result.returncode, result.stdout) == (2, "")
    assert "--no-pr" in result.stderr


def test_merge_check_rejects_a_path_outside_a_repo(tmp_path: Path) -> None:
    result = _run_merge_check(tmp_path, "--no-pr")
    assert (result.returncode, result.stdout) == (2, "")
    assert "not inside a git work tree" in result.stderr


def test_merge_check_no_pr_reads_local_copies_only(
    main_repo: Path, gh_bin: Path
) -> None:
    _commit_config(main_repo, FALSE)
    _publish(main_repo)
    git_in(main_repo, "rm", "-q", CONFIG)

    allowed = _run_merge_check(main_repo, "--no-pr")
    assert (allowed.returncode, allowed.stdout) == (0, "true\n")
    assert allowed.stderr == SET_HEAD_INFO

    _write_project_config_yaml(main_repo, FALSE)
    refused = _run_merge_check(main_repo, "--no-pr")
    assert (refused.returncode, refused.stdout) == (1, "false\n")
    assert gh_calls(gh_bin) == []


# --- origin/HEAD is not consulted -----------------------------------------------


def _dangle_origin_head(repo: Path) -> None:
    git_in(
        repo,
        "symbolic-ref",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/no-such-branch",
    )


def test_stale_origin_head_base_ref_false_does_not_arm(
    main_repo: Path, gh_bin: Path
) -> None:
    _commit_config(main_repo, FALSE)
    _publish(main_repo)
    wt = _worktree(main_repo)
    git_in(main_repo, "rm", "-q", CONFIG)
    _commit_config(wt, TRUE)
    _dangle_origin_head(main_repo)

    assert _run_check_allowed(wt).returncode == 1
    assert _run_arm(wt, gh_bin).returncode == _mod.EXIT_ARM_DISALLOWED
    assert _run_merge_check(wt, "--pr", _ARM_PR).returncode == 1
    assert _merges(gh_bin) == []


@pytest.mark.parametrize("dangling", [False, True])
def test_existing_setup_unset_origin_head_still_arms(
    main_repo: Path, gh_bin: Path, dangling: bool
) -> None:
    _commit_config(main_repo, KEYLESS)
    _publish(main_repo)
    wt = _worktree(main_repo)
    if dangling:
        _dangle_origin_head(main_repo)

    check = _run_check_allowed(wt)
    arm = _run_arm(wt, gh_bin)

    assert (check.returncode, check.stdout, check.stderr) == (0, "true\n", "")
    assert arm.returncode == 0, arm.stderr
    assert json.loads(arm.stdout)["status"] == "armed"


@pytest.mark.parametrize(
    "view",
    [
        pytest.param(_view(state="MERGED"), id="not-open"),
        pytest.param("not json", id="unparsable"),
        pytest.param("[]", id="not-an-object"),
        pytest.param('{"state":"OPEN"}', id="no-base"),
    ],
)
def test_no_pr_context_reports_set_head_and_does_not_refuse(
    main_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, view: str
) -> None:
    _install_gh(tmp_path, monkeypatch, view)
    _commit_config(main_repo, FALSE)
    _publish(main_repo)
    git_in(main_repo, "checkout", "-b", "feature")
    _commit_config(main_repo, KEYLESS)

    result = _run_check_allowed(main_repo)

    assert (result.returncode, result.stdout) == (0, "true\n")
    assert result.stderr == SET_HEAD_INFO


def test_no_pr_context_when_gh_cannot_run(
    main_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gh that fails is no PR context for the check, but not for a known PR."""
    fake_bin = _install_gh(tmp_path, monkeypatch, _view())
    (fake_bin / "gh").write_text("#!/bin/sh\necho 'no pull requests' >&2\nexit 1\n")
    _publish(main_repo)

    check = _run_check_allowed(main_repo)

    assert (check.returncode, check.stderr) == (0, SET_HEAD_INFO)
    assert _run_merge_check(main_repo, "--pr", _ARM_PR).returncode == 2


# --- the base ref comes from the PR ----------------------------------------------


def test_base_ref_comes_from_the_pr(
    main_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = _install_gh(tmp_path, monkeypatch, _verify_view("develop"))
    git_in(main_repo, "checkout", "-b", "develop")
    _commit_config(main_repo, FALSE)
    git_in(main_repo, "checkout", "main")
    _publish(main_repo, head="main")
    wt = _worktree(main_repo)

    check = _run_check_allowed(wt)

    assert check.returncode == 1
    assert f"origin/develop:{CONFIG}" in check.stderr
    assert _run_arm(wt, fake_bin).returncode == _mod.EXIT_ARM_DISALLOWED
    assert _run_merge_check(wt, "--pr", _ARM_PR).returncode == 1
    assert f"origin/develop:{CONFIG}" in "".join(_verify_warnings(wt))


def _verify_warnings(wt: Path) -> list[str]:
    summary = _verify(wt)
    warnings = summary["warnings"]
    assert isinstance(warnings, list)
    return [str(w) for w in warnings]


def _verify(wt: Path) -> dict[str, object]:
    done = subprocess.run(
        [
            *_python(False),
            str(_SCRIPT),
            "verify",
            "--require-automerge",
            "--require-monitor",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=wt,
    )
    loaded = json.loads(done.stdout)
    assert isinstance(loaded, dict)
    return loaded


def _verify_view(base: str = "main") -> str:
    return json.dumps(
        {
            "number": int(_ARM_PR),
            "state": "OPEN",
            "autoMergeRequest": None,
            "baseRefName": base,
        }
    )


def test_verify_downgrades_on_base_ref_veto(
    main_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_gh(tmp_path, monkeypatch, _verify_view())
    _commit_config(main_repo, FALSE)
    _publish(main_repo)
    wt = _worktree(main_repo)
    git_in(main_repo, "rm", "-q", CONFIG)
    _commit_config(wt, TRUE)
    head = git_in(wt, "rev-parse", "HEAD")
    hold = subprocess.run(
        [
            *_python(False),
            str(_SCRIPT),
            "ci-hold",
            "set",
            "--base",
            "main",
            "--gates-json",
            '[{"gate": "g", "checks": ["c"]}]',
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=wt,
    )
    assert hold.returncode == 0, (hold.stderr, head)

    summary = _verify(wt)

    checks = summary["checks"]
    assert isinstance(checks, list)
    required = {c["name"]: c["required"] for c in checks}
    assert required["automerge-enabled"] is False
    assert required["monitor-registered"] is False
    warnings = _verify_warnings(wt)
    assert len(warnings) == 1
    assert f"declared in origin/main:{CONFIG}" in warnings[0]
    assert "hold" not in warnings[0]


def test_verify_main_checkout_veto_downgrades_and_malformed_does_not(
    main_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_gh(tmp_path, monkeypatch, _verify_view())
    _publish(main_repo)
    wt = _worktree(main_repo)
    _write_project_config_yaml(main_repo, FALSE)
    assert str(main_repo.resolve() / CONFIG) in "".join(_verify_warnings(wt))

    _write_project_config_yaml(main_repo, BROKEN_WITH_KEY)
    assert _verify_warnings(wt) == []


def test_verify_keeps_required_when_the_pr_base_cannot_be_read(
    main_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_gh(tmp_path, monkeypatch, json.dumps({"number": 42, "state": "OPEN"}))
    _commit_config(main_repo, FALSE)
    _publish(main_repo)
    wt = _worktree(main_repo)
    git_in(main_repo, "rm", "-q", CONFIG)
    _commit_config(wt, TRUE)
    assert _verify_warnings(wt) == []


def test_verify_keeps_the_local_warning_for_a_worktree_false(
    main_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_gh(tmp_path, monkeypatch, _verify_view())
    _commit_config(main_repo, FALSE)
    _publish(main_repo)
    warnings = _verify_warnings(_worktree(main_repo))
    assert warnings
    assert "declared in" not in "".join(warnings)


def test_verify_reads_no_config_copy_when_arming_is_not_required(
    main_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = _install_gh(tmp_path, monkeypatch, _verify_view())
    _publish(main_repo)
    subprocess.run(
        [*_python(False), str(_SCRIPT), "verify", "--json"],
        capture_output=True,
        check=False,
        cwd=_worktree(main_repo),
    )
    calls = gh_calls(fake_bin)
    assert calls
    assert all("baseRefName" not in arg for call in calls for arg in call)


def test_base_ref_is_fetched_when_tracking_ref_absent_or_old(
    main_repo: Path, gh_bin: Path
) -> None:
    del gh_bin
    _publish(main_repo)
    wt = _worktree(main_repo)
    old = git_in(main_repo, "rev-parse", "origin/main")
    _commit_config(main_repo, FALSE)
    git_in(main_repo, "push", "origin", "main")
    git_in(main_repo, "update-ref", "refs/remotes/origin/main", old)
    git_in(main_repo, "reset", "--hard", old)
    assert _run_merge_check(wt, "--pr", _ARM_PR).returncode == 1

    git_in(main_repo, "update-ref", "-d", "refs/remotes/origin/main")
    assert _run_merge_check(wt, "--pr", _ARM_PR).returncode == 1


def test_failed_fetch_falls_back_to_the_tracking_ref(
    main_repo: Path, gh_bin: Path
) -> None:
    del gh_bin
    _commit_config(main_repo, FALSE)
    origin = _publish(main_repo)
    wt = _worktree(main_repo)
    git_in(main_repo, "rm", "-q", CONFIG)
    origin.rename(origin.with_name("moved-away"))
    assert _run_merge_check(wt, "--pr", _ARM_PR).returncode == 1


def test_unresolvable_base_ref_refuses(
    main_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = _install_gh(tmp_path, monkeypatch, _view("no-such-base"))
    _publish(main_repo)

    for result in (
        _run_check_allowed(main_repo),
        _run_merge_check(main_repo, "--pr", _ARM_PR),
        _run_arm(main_repo, fake_bin),
    ):
        assert result.returncode == 2
        assert "origin/no-such-base" in result.stderr
    assert _merges(fake_bin) == []


def test_gh_cannot_name_base(
    main_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = _install_gh(tmp_path, monkeypatch, '{"state":"OPEN"}')
    _publish(main_repo)

    arm = _run_arm(main_repo, fake_bin, "--attempts", "3")
    merge = _run_merge_check(main_repo, "--pr", _ARM_PR)

    assert arm.returncode == 1
    out = json.loads(arm.stdout)
    assert (out["status"], out["attempts"]) == ("failed", 0)
    assert out["gh_stderr"].startswith("pr_base_unreadable: ")
    base_read = ["pr", "view", _ARM_PR, "--json", "baseRefName"]
    # Three bounded reads by the arm, one by the merge check.
    assert gh_calls(fake_bin) == [base_read] * 4
    assert (merge.returncode, merge.stdout) == (2, "false\n")
    assert "baseRefName" in merge.stderr


def test_arm_retries_a_base_read_that_recovers(
    main_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = _install_gh(tmp_path, monkeypatch, _view())
    shim = fake_bin / "gh"
    real = fake_bin / "gh-real"
    shim.rename(real)
    shim.write_text(
        '#!/bin/sh\nDIR=$(dirname "$0")\n'
        'if [ ! -f "$DIR/failed" ]; then : > "$DIR/failed"; exit 1; fi\n'
        'exec "$DIR/gh-real" "$@"\n'
    )
    shim.chmod(0o755)
    _publish(main_repo)

    arm = _run_arm(main_repo, fake_bin)

    assert arm.returncode == 0, arm.stderr
    assert json.loads(arm.stdout)["status"] == "armed"
    # The failed first read never reached the recording shim: one good read, no more.
    base_read = ["pr", "view", _ARM_PR, "--json", "baseRefName"]
    assert gh_calls(fake_bin).count(base_read) == 1


# --- local rows and the no-remote case ---------------------------------------------


def test_local_veto_and_hold_make_no_gh_call(main_repo: Path, gh_bin: Path) -> None:
    _publish(main_repo)
    wt = _worktree(main_repo)
    _write_project_config_yaml(main_repo, FALSE)
    assert _run_check_allowed(wt).returncode == 1
    arm = _run_arm(wt, gh_bin)
    assert arm.returncode == _mod.EXIT_ARM_DISALLOWED
    assert str(main_repo.resolve() / CONFIG) in json.loads(arm.stdout)["detail"]

    (main_repo / CONFIG).unlink()
    set_hold = subprocess.run(
        [
            *_python(False),
            str(_SCRIPT),
            "ci-hold",
            "set",
            "--base",
            "main",
            "--gates-json",
            '[{"gate": "g", "checks": ["c"]}]',
            "--repo-path",
            str(wt),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert set_hold.returncode == 0, set_hold.stderr
    head = git_in(wt, "rev-parse", "HEAD")
    assert _run_check_allowed(wt).returncode == 1
    held = _run_arm(wt, gh_bin, head_sha=head)
    assert held.returncode == _mod.EXIT_ARM_DISALLOWED
    assert "hold active" in held.stderr
    assert gh_calls(gh_bin) == []


def test_no_origin_remote_skips_base_ref_read(main_repo: Path, gh_bin: Path) -> None:
    git_in(main_repo, "remote", "add", "upstream", str(main_repo))

    check = _run_check_allowed(main_repo)
    merge = _run_merge_check(main_repo, "--pr", _ARM_PR)
    no_pr = _run_merge_check(main_repo, "--no-pr")

    for result in (check, merge, no_pr):
        assert (result.returncode, result.stdout, result.stderr) == (0, "true\n", "")
    assert gh_calls(gh_bin) == []


# --- content rules --------------------------------------------------------------


@pytest.mark.parametrize(
    "content", [BROKEN_WITH_KEY, 'pr:\n  auto_merge: "false"\n'], ids=["yaml", "type"]
)
def test_branch_edited_malformed_or_non_boolean_refuses(
    main_repo: Path, gh_bin: Path, content: str
) -> None:
    _publish(main_repo)
    wt = _worktree(main_repo)
    _write_project_config_yaml(wt, content)
    check = _run_check_allowed(wt)
    assert (check.returncode, check.stdout) == (2, "false\n")
    assert _run_arm(wt, gh_bin).returncode == 2
    assert gh_calls(gh_bin) == []


def _place(main_repo: Path, source: str, content: str) -> Path:
    """Put *content* only in *source*; return the worktree to check."""
    if source == "base-ref":
        _commit_config(main_repo, content)
        _publish(main_repo)
        wt = _worktree(main_repo)
        git_in(main_repo, "rm", "-q", CONFIG)
        git_in(wt, "rm", "-q", CONFIG)
        return wt
    _publish(main_repo)
    wt = _worktree(main_repo)
    _write_project_config_yaml(main_repo, content)
    return wt


@pytest.mark.parametrize("source", ["base-ref", "main-checkout"])
def test_source_malformed_with_key_refuses(
    main_repo: Path, gh_bin: Path, source: str
) -> None:
    wt = _place(main_repo, source, BROKEN_WITH_KEY)
    results = [
        _run_check_allowed(wt),
        _run_merge_check(wt, "--pr", _ARM_PR),
        _run_arm(wt, gh_bin),
    ]
    assert [r.returncode for r in results] == [2, 2, 2]
    assert all("invalid YAML" in r.stderr for r in results)
    assert _merges(gh_bin) == []


@pytest.mark.parametrize("source", ["base-ref", "main-checkout"])
def test_source_malformed_without_key_allows(
    main_repo: Path, gh_bin: Path, source: str
) -> None:
    wt = _place(main_repo, source, BROKEN_KEYLESS + "\n# auto_merge: false\n")
    assert _run_check_allowed(wt).returncode == 0
    assert _run_merge_check(wt, "--pr", _ARM_PR).returncode == 0
    assert _run_arm(wt, gh_bin).returncode == 0


def test_main_checkout_unreadable_file_refuses(main_repo: Path) -> None:
    wt = _worktree(main_repo, "main")
    (main_repo / CONFIG).mkdir(parents=True)
    result = _run_merge_check(wt, "--no-pr")
    assert result.returncode == 2
    assert str(main_repo.resolve() / CONFIG) in result.stderr


@pytest.mark.parametrize(
    ("failing", "expected"),
    [
        ("--git-common-dir", "git common dir"),
        ("remote", "remotes"),
        ("ls-tree", "origin/main"),
        ("cat-file", "origin/main"),
    ],
)
def test_base_ref_git_failure_refuses(
    main_repo: Path,
    gh_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failing: str,
    expected: str,
) -> None:
    """A git read that times out is undeterminable, never "no veto"."""
    del gh_bin
    _commit_config(main_repo, TRUE)
    _publish(main_repo)
    real = _mod._bounded

    def _bounded(cmd: list[str], *, cwd: Path) -> Result:
        if failing in cmd:
            raise subprocess.TimeoutExpired(cmd, 1)
        done = real(cmd, cwd=cwd)
        assert isinstance(done, subprocess.CompletedProcess)
        return done

    monkeypatch.setattr(_mod, "_bounded", _bounded)
    repo = ["--repo-path", str(main_repo)]
    for argv in (
        ["check-merge-allowed", *repo, "--pr", _ARM_PR],
        ["check-automerge-allowed", *repo],
    ):
        assert _mod.main(argv) == 2
        captured = capsys.readouterr()
        assert captured.out == "false\n"
        assert expected in captured.err
    arm = ["arm-automerge", _ARM_PR, *repo, "--head-sha", "a" * 40]
    assert _mod.main(arm) == 2
    assert expected in capsys.readouterr().err


@pytest.mark.parametrize(
    ("content", "code"),
    [
        pytest.param(None, 0, id="no-file"),
        pytest.param(KEYLESS, 0, id="no-key"),
        pytest.param(TRUE, 0, id="true"),
        pytest.param(FALSE, 1, id="false"),
        pytest.param("pr:\n  auto_merge: maybe\n", 2, id="bad-value"),
    ],
)
@pytest.mark.parametrize("source", ["base-ref", "main-checkout"])
def test_setting_matrix(
    main_repo: Path, gh_bin: Path, source: str, content: str | None, code: int
) -> None:
    del gh_bin
    if content is None:
        _publish(main_repo)
        wt = _worktree(main_repo)
    else:
        wt = _place(main_repo, source, content)
    assert _run_check_allowed(wt).returncode == code
    assert _run_merge_check(wt, "--pr", _ARM_PR).returncode == code


# --- committed symlinks -----------------------------------------------------------


def _commit_symlink(repo: Path, link: str, target: str) -> None:
    path = repo / link
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)
    git_in(repo, "add", link)
    git_in(repo, "commit", "-m", f"link {link}")


def _publish_and_clear(repo: Path) -> None:
    """Publish, then empty the main checkout so only the base ref carries config."""
    _publish(repo)
    git_in(repo, "rm", "-rq", ".")


def test_committed_symlink_config_followed_once(main_repo: Path, gh_bin: Path) -> None:
    del gh_bin
    (main_repo / "shared.yaml").write_text(FALSE)
    git_in(main_repo, "add", "shared.yaml")
    _commit_symlink(main_repo, CONFIG, "../shared.yaml")
    _publish_and_clear(main_repo)
    assert _run_merge_check(main_repo, "--pr", _ARM_PR).returncode == 1


@pytest.mark.parametrize("kind", ["directory", "symlinked-directory"])
def test_committed_claude_directory_without_a_config_allows(
    main_repo: Path, gh_bin: Path, kind: str
) -> None:
    del gh_bin
    real = ".claude" if kind == "directory" else "agent"
    (main_repo / real).mkdir()
    (main_repo / real / "CLAUDE.md").write_text("notes")
    git_in(main_repo, "add", real)
    git_in(main_repo, "commit", "-m", "notes")
    if kind == "symlinked-directory":
        _commit_symlink(main_repo, ".claude", "agent")
    _publish(main_repo)
    assert _run_merge_check(main_repo, "--pr", _ARM_PR).returncode == 0


def test_committed_config_directory_symlink_is_followed(
    main_repo: Path, gh_bin: Path
) -> None:
    del gh_bin
    (main_repo / "agent").mkdir()
    (main_repo / "agent" / "project-config.yaml").write_text(FALSE)
    git_in(main_repo, "add", "agent")
    _commit_symlink(main_repo, ".claude", "agent")
    _publish_and_clear(main_repo)
    assert _run_merge_check(main_repo, "--pr", _ARM_PR).returncode == 1


@pytest.mark.parametrize(
    "target",
    ["../../outside.yaml", "/etc/project-config.yaml", "../missing.yaml", "../two"],
)
def test_committed_symlink_that_cannot_be_followed_refuses(
    main_repo: Path, gh_bin: Path, target: str
) -> None:
    del gh_bin
    (main_repo / "real.yaml").write_text(FALSE)
    git_in(main_repo, "add", "real.yaml")
    _commit_symlink(main_repo, "two", "real.yaml")
    _commit_symlink(main_repo, CONFIG, target)
    _publish_and_clear(main_repo)
    result = _run_merge_check(main_repo, "--pr", _ARM_PR)
    assert result.returncode == 2
    assert f"origin/main:{CONFIG}" in result.stderr


# --- omitted --repo-path and the PyYAML-free interpreter ----------------------------


def _check_in(cwd: Path) -> Result:
    return subprocess.run(
        [*_python(False), str(_SCRIPT), "check-automerge-allowed"],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
    )


def test_check_without_repo_path_from_subdirectory_and_config_less_worktree(
    main_repo: Path, gh_bin: Path, tmp_path: Path
) -> None:
    del gh_bin
    _publish(main_repo)
    wt = _worktree(main_repo)
    _write_project_config_yaml(main_repo, FALSE)
    subdir = main_repo / "src"
    subdir.mkdir()
    assert _check_in(subdir).returncode == 1
    assert _check_in(wt).returncode == 1

    outside = tmp_path / "outside"
    outside.mkdir()
    assert _check_in(outside).returncode == 0
    _write_project_config_yaml(outside, FALSE)
    vetoed = _check_in(outside)
    assert vetoed.returncode == 1
    assert "declared in worktree config" in vetoed.stderr


@pytest.mark.parametrize("source", ["base-ref", "main-checkout"])
def test_without_pyyaml_committed_false_still_vetoes(
    main_repo: Path, gh_bin: Path, source: str
) -> None:
    wt = _place(main_repo, source, FALSE)
    assert _run_check_allowed(wt, no_site=True).returncode == 1
    assert _run_merge_check(wt, "--pr", _ARM_PR, no_site=True).returncode == 1
    arm = _run_arm(wt, gh_bin, no_site=True)
    assert arm.returncode == _mod.EXIT_ARM_DISALLOWED


def test_layout_without_a_dot_git_common_dir_has_no_main_checkout_source(
    main_repo: Path, tmp_path: Path, gh_bin: Path
) -> None:
    """A separate git dir's parent is not a checkout, so nothing is read there."""
    del gh_bin
    work = tmp_path / "work"
    (tmp_path / "store").mkdir()
    _git_sandbox.run(
        "clone",
        "--separate-git-dir",
        str(tmp_path / "store" / "repo.git"),
        str(add_bare_origin(main_repo)),
        str(work),
        cwd=tmp_path,
    )
    _write_project_config_yaml(tmp_path / "store", FALSE)
    _write_project_config_yaml(work, FALSE)
    assert _run_merge_check(work, "--no-pr").returncode == 0
