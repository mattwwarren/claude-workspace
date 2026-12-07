"""The Step 2.5 gate paths outlive the setup call until Gate teardown (#4143).

A headless worker runs each fenced block as its own Bash call. The setup fence
used to arm an ``EXIT`` trap, so the worktree, ``TMPDIR`` and owner claim were
removed when the setup call ended, and gate 2, gate 3 and every deferred row
found no worktree. The setup fence now disarms its traps as its last line on
success, and an explicit Gate teardown fence claims, removes, then releases.

Every executed test below drives each step as its own ``bash -c`` (one
``bed.run`` each) and none creates ``$TMPWT`` itself: a pre-created directory
would hide the defect. Where a stable worker identity is needed the test passes
``CLAUDE_PID`` naming the pytest process, an ancestor of every fence.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from tests._shared.git_repos import git_in
from tests._shared.guard_fences import substitute_fence_placeholders
from tests._shared.step25_gates import (
    GATE_BASE,
    GATE_BRANCH,
    GateBed,
    assert_gate_key_helper_missing,
    fill_gate_fence,
    gate2_fence,
    gate2_section,
    gate_cleanup_text,
    gate_setup_body,
    impl_gate3_fence,
    impl_gate_setup_fence,
    impl_gate_teardown_fence,
    plant_gate_sentinel,
)
from tests._shared.workflow_text import _cmd

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Callable
    from pathlib import Path

pytestmark = [
    pytest.mark.usefixtures("clean_gate_env"),
    pytest.mark.platform_sensitive,
]

_WORKER = {"CLAUDE_PID": str(os.getpid())}
_TEARDOWN_LEAD = (
    "**Gate teardown (every exit from Step 2.5 after a successful Gate setup).**"
)
_CLEANED_FLAG = "GATE_WT_CLEANED"


def _teardown_body() -> str:
    return fill_gate_fence(impl_gate_teardown_fence())


def _gate2_body() -> str:
    return substitute_fence_placeholders(
        gate2_fence(),
        {"branch-name": GATE_BRANCH, "ticket-id": "4143", "base": GATE_BASE},
    )


def _gate3(
    bed: GateBed,
    repo: Path,
    test_command: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    body = fill_gate_fence(impl_gate3_fence(), test_command=test_command)
    return bed.run(body, repo, env)


def _setup_ok(
    bed: GateBed, repo: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    result = bed.run(gate_setup_body(), repo, env)
    assert result.returncode == 0, result.stdout + result.stderr
    return result


def _lock_only(bed: GateBed) -> bool:
    return all(path.suffix == ".lock" for path in bed.gate_root.iterdir())


_WORKERS = (
    pytest.param({}, id="shell-pid-claimant"),
    pytest.param(_WORKER, id="claude-pid-claimant"),
)


# --- Executed: the gate paths survive the setup call ---------------------------


@pytest.mark.parametrize("env", _WORKERS)
def test_gate3_runs_in_the_worktree_the_setup_call_created(
    tmp_path: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    env: dict[str, str],
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    _setup_ok(bed, repo, env)
    result = _gate3(bed, repo, "test -f feature.py && printf RAN", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.endswith("RAN")


@pytest.mark.parametrize("env", _WORKERS)
def test_setup_call_leaves_the_worktree_tmpdir_and_owner_record(
    tmp_path: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    env: dict[str, str],
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    tmpwt, tmpdir, owner = bed.paths(repo)
    _setup_ok(bed, repo, env)
    assert (tmpwt / "feature.py").is_file()
    assert tmpdir.is_dir()
    assert owner.is_file()


def test_gate2_runs_in_a_later_call_against_the_persisted_worktree(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    (repo / ".cw").mkdir()
    _setup_ok(bed, repo)
    result = bed.run(_gate2_body(), repo)
    assert result.returncode == 0, result.stdout + result.stderr
    touched = (repo / ".cw" / "touched-files.txt").read_text(encoding="utf-8")
    assert touched.splitlines() == ["feature.py"]


def test_a_later_gate_row_reads_what_an_earlier_row_wrote_in_the_worktree(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    _setup_ok(bed, repo)
    producer = _gate3(bed, repo, "printf report > coverage.xml")
    assert producer.returncode == 0, producer.stdout + producer.stderr
    consumer = _gate3(bed, repo, "test -f coverage.xml && printf CONSUMED")
    assert consumer.returncode == 0, consumer.stdout + consumer.stderr
    assert consumer.stdout.endswith("CONSUMED")


def test_a_second_setup_by_another_worker_is_refused_and_leaves_the_worktree(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    tmpwt, _, owner = bed.paths(repo)
    _setup_ok(bed, repo, _WORKER)
    sentinel = plant_gate_sentinel(tmpwt)
    refused = bed.run(gate_setup_body(), repo)
    assert refused.returncode == 1, refused.stdout + refused.stderr
    assert "gate path in use by a live run" in refused.stderr
    assert sentinel.read_text(encoding="utf-8") == "keep\n"
    assert owner.is_file()


# --- Executed: Gate teardown ---------------------------------------------------


@pytest.mark.parametrize(
    ("env", "takeover_note"),
    [
        pytest.param({}, "previous owner is gone", id="shell-pid-claimant"),
        pytest.param(_WORKER, "previous gate shell", id="claude-pid-claimant"),
    ],
)
def test_teardown_after_a_failing_gate_removes_the_paths_and_the_record(
    tmp_path: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    env: dict[str, str],
    takeover_note: str,
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    tmpwt, tmpdir, owner = bed.paths(repo)
    _setup_ok(bed, repo, env)
    failing = _gate3(bed, repo, "false", env)
    assert failing.returncode == 1
    assert tmpwt.is_dir()
    result = bed.run(_teardown_body(), repo, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert takeover_note in result.stderr
    assert not tmpwt.exists()
    assert not tmpdir.exists()
    assert not owner.exists()


def test_teardown_run_from_inside_the_gate_worktree_still_releases_the_record(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    tmpwt, tmpdir, owner = bed.paths(repo)
    _setup_ok(bed, repo)
    # A copy of the helper inside the tree teardown deletes: resolving it from
    # there would leave the release to run a script that no longer exists.
    scripts = tmpwt / ".claude" / "scripts"
    scripts.mkdir(parents=True)
    assert bed.script is not None
    (scripts / "gate_key.py").write_text(
        bed.script.read_text(encoding="utf-8"), encoding="utf-8"
    )
    result = bed.run(_teardown_body(), tmpwt)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not tmpwt.exists()
    assert not tmpdir.exists()
    assert not owner.exists()


def test_teardown_twice_is_idempotent(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    _setup_ok(bed, repo, _WORKER)
    first = bed.run(_teardown_body(), repo, _WORKER)
    second = bed.run(_teardown_body(), repo, _WORKER)
    assert first.returncode == 0, first.stdout + first.stderr
    assert second.returncode == 0, second.stdout + second.stderr
    assert _lock_only(bed)


def test_teardown_is_skipped_while_another_live_run_owns_the_path(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    tmpwt, tmpdir, owner = bed.paths(repo)
    _setup_ok(bed, repo, _WORKER)
    sentinel = plant_gate_sentinel(tmpwt)
    before = owner.read_text(encoding="utf-8")
    result = bed.run(_teardown_body(), repo)
    assert result.returncode == 3, result.stdout + result.stderr
    assert "GATE_TEARDOWN_SKIPPED" in result.stdout
    assert sentinel.read_text(encoding="utf-8") == "keep\n"
    assert tmpdir.is_dir()
    assert owner.read_text(encoding="utf-8") == before


def test_teardown_with_no_helper_stops_at_the_missing_helper_line(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path, install=False)
    repo, _ = make_git_repo_with_origin("clone")
    result = bed.run(_teardown_body(), repo)
    assert result.returncode == 3, result.stdout + result.stderr
    assert_gate_key_helper_missing(result.stdout)
    assert "GATE_TEARDOWN_FAILED" not in result.stdout


def test_a_failed_worktree_add_still_cleans_up_in_the_setup_call(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    tmpwt, tmpdir, owner = bed.paths(repo)
    git_in(repo, "update-ref", "-d", f"refs/remotes/origin/{GATE_BRANCH}")
    result = bed.run(gate_setup_body(), repo)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "IMPL_FAILED: git worktree add exited" in result.stdout
    assert not tmpwt.exists()
    assert not tmpdir.exists()
    assert not owner.exists()


def test_a_dead_session_leaves_paths_the_next_setup_takes_over_and_removes(
    tmp_path: Path, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
) -> None:
    bed = GateBed(tmp_path)
    repo, _ = make_git_repo_with_origin("clone")
    tmpwt, _, owner = bed.paths(repo)
    # The trailing echo keeps the driver shell from exec-ing the child, so the
    # worker named by CW_GATE_OWNER_PID is the driver and dies with the call.
    driver = f'export CW_GATE_OWNER_PID=$$\ncd "{repo}"\nbash -c "$FENCE"\necho done\n'
    first = bed.run(driver, tmp_path, {"FENCE": gate_setup_body(echo_paths=False)})
    assert first.returncode == 0, first.stdout + first.stderr
    assert owner.is_file()
    sentinel = plant_gate_sentinel(tmpwt)
    second = bed.run(gate_setup_body(), repo)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "previous owner is gone" in second.stderr
    assert not sentinel.exists()
    assert (tmpwt / "feature.py").is_file()


# --- Text ------------------------------------------------------------------------


def test_teardown_claims_before_it_removes_and_hands_the_generation_back() -> None:
    fence = impl_gate_teardown_fence()
    claim = fence.index("--claim --key")
    assert claim < fence.index("git worktree remove --force")
    assert claim < fence.index("rm -rf")
    assert "GATE_GEN=$(exec python3" in fence
    cleanup = gate_cleanup_text(fence)
    assert '--release --key "$GATE_KEY" --generation "$GATE_GEN"' in cleanup


def test_teardown_cleanup_body_is_the_setup_body_minus_the_run_once_guard() -> None:
    setup = gate_cleanup_text(impl_gate_setup_fence()).splitlines()
    kept = [line for line in setup if _CLEANED_FLAG not in line]
    assert len(kept) == len(setup) - 1
    assert gate_cleanup_text(impl_gate_teardown_fence()).splitlines() == kept


def test_teardown_arms_only_signal_traps_so_the_setup_locator_stays_unique() -> None:
    fence = impl_gate_teardown_fence()
    assert "trap gate_wt_cleanup EXIT" not in fence
    assert "trap 'gate_wt_cleanup; exit 143' INT TERM" in fence


def test_setup_fence_disarms_its_traps_as_its_last_line() -> None:
    lines = [line for line in impl_gate_setup_fence().splitlines() if line.strip()]
    assert lines[-1] == "trap - EXIT INT TERM"


def _paragraph(content: str, lead: str) -> str:
    start = content.index(lead)
    return content[start : content.index("\n\n", start)]


def test_doc_runs_teardown_on_every_check_failure_and_the_pass_path() -> None:
    content = _cmd("auto-dev-impl.md")
    assert _TEARDOWN_LEAD in content
    failure = _paragraph(content, "**On gate failure (gate setup itself")
    passed = _paragraph(content, "**On all gates pass:**")
    assert "Gate teardown" in failure
    assert "do not run Gate teardown" in failure
    assert "stay for later rows until Gate teardown" in content
    assert "Gate teardown" in passed
    assert "Checkpoint 2" in passed


def test_doc_teardown_paragraph_states_its_condition_and_friction_only_rule() -> None:
    paragraph = _paragraph(_cmd("auto-dev-impl.md"), _TEARDOWN_LEAD)
    assert "only if this run's Gate setup fence exited 0" in paragraph
    assert "IMPL_FAILED: gate cleanup failed" in paragraph
    assert "GATE_KEY_HELPER_MISSING:" in paragraph
    assert "friction-only" in paragraph
    assert "impl_gate_teardown_incomplete" in paragraph


def test_gate2_section_points_its_blocked_exits_at_gate_teardown() -> None:
    assert "Gate teardown" in gate2_section()
