"""Post-fix quality gates in the codex fix loop (#3056, RFC 0018 A1).

Unit classes pin the cycle-start planner (:func:`plan_cycle_gates`), the
runner (:func:`run_cycle_gates`) and its signal-only slow-gate ceiling. The
wiring class drives the real loop over a real git repo, so a red, dirtied or
unavailable gate parks ``codex_fix_gate_failed`` through the same preserve and
reset path every other restorable breach takes, and the cycle-start pin (R22)
is proved by rewriting the detector and CLAUDE.md during the fix turn.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cw.codex_fix_loop import commit, gate_autofix, gates
from cw.codex_fix_loop.gates import (
    GateFailure,
    GatePlan,
    GateScope,
    GateUnavailableError,
    PlannedGate,
    gate_failure_breach,
    plan_cycle_gates,
    resolve_prep_pr_state,
    run_cycle_gates,
)
from cw.codex_review import CODEX_ERROR, CODEX_FIX_GATE_FAILED
from cw.codex_runner import CodexRunResult
from cw.models.enums import OrchestratorEventType
from cw.stage_verification.baseline import (
    CycleBaseline,
    capture_cycle_baseline,
    cycle_touched_paths,
    staged_cycle_tree,
)
from cw.stage_verification.fence import LEFT_STAGED_HINT
from tests._codex_review_helpers import (
    FAKE_REREVIEW_REASON,
    PrepPrStateStub,
    _autofix_outcomes,
    _drive_loop,
    _FakeRunner,
    _is_fix_argv,
    assert_clean_after_refusal,
    rewrite_hook_body,
)
from tests._hold_clock import Hold, HoldClock, install_hold_clock, wait_for_path
from tests._shared.git_repos import (
    CAFE_NAME,
    CAFE_QUOTED,
    DIR_TO_FILE_SH,
    add_bare_origin,
    commit_tracked_file,
    git_in,
    write_non_utf8_named_file,
)
from tests.test_codex_fix_loop_convergence import _accepted
from tests.test_prep_pr_script_resolution import (
    PREP_PR_PATH,
    RESOLVER_ANCHOR,
    _fence_after,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from cw.auto_dev_result import AutoDevResult

_LOGGER = "cw.codex_fix_loop.gates"
_SCOPE = GateScope(ticket_id="T-1", client="test", session_id="s-1", cycle=1)
_CEILING = 5.0
_SLOW_CEILING = 0.2
_INTERRUPT_TICK = 2
_MIN_OUTPUT_GAP_S = 0.3
_NONE_FRICTION = "codex_fix_gates_none_detected"
_AUTOFIXED_FRICTION = "codex_fix_gate_autofixed"
_FMT_CHECK = "grep -q '^x = 1$' tracked.py"
_FMT_FIX = "printf 'x = 1\\n' > tracked.py"
_TRACKED_TOUCHED = frozenset({"tracked.py"})
# The non-ASCII name and its C-quoted spelling live once, in tests._shared.
_CAFE = CAFE_NAME
_CAFE_QUOTED = CAFE_QUOTED
_CAFE_CHECK = f"grep -q '^z = 1$' {_CAFE}"
_CAFE_FIX = f"printf 'z = 1\\n' > {_CAFE}"
_SCRATCH_PREFIX = "cw-gate-"
_RENDEZVOUS_POLLS = 200
_RENDEZVOUS_SLEEP_S = 0.05
_THREAD_JOIN_S = 30.0
# The real default, captured before the autouse fixture below swaps it out.
_REAL_SCRATCH_ROOTS = gates._SCRATCH_ROOT_CANDIDATES


@pytest.fixture(autouse=True)
def _fast_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gates, "_POLL_SECONDS", 0.05)


@pytest.fixture(autouse=True)
def scratch_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep every gate's private scratch dir off the real ``/tmp`` (#3646)."""
    root = tmp_path / "scratch-root"
    root.mkdir()
    monkeypatch.setattr(gates, "_SCRATCH_ROOT_CANDIDATES", (str(root),))
    return root


@pytest.fixture
def slow_events(capture_events: Callable[..., list[tuple]]) -> list[tuple]:
    return capture_events(_LOGGER, OrchestratorEventType.CODEX_FIX_GATE_SLOW)


@pytest.fixture
def hold_clock(state: Path, monkeypatch: pytest.MonkeyPatch) -> HoldClock:
    """Gate timing advances only while a held child is in flight (#3585)."""
    return install_hold_clock(monkeypatch, gates, state)


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir()
    return path


@pytest.fixture
def repo(make_git_repo: Callable[..., Path]) -> Path:
    path = make_git_repo("gates-wt")
    commit_tracked_file(path, "tracked.py", "x = 1\n")
    (path / ".gitignore").write_text(".coverage\n", encoding="utf-8")
    git_in(path, "add", ".gitignore")
    git_in(path, "commit", "-m", "ignore coverage")
    return path


@pytest.fixture
def home_stub(state: Path) -> PrepPrStateStub:
    return PrepPrStateStub(Path.home() / ".claude" / "scripts", state)


def _log_cmd(log: Path, name: str, body: str = "") -> str:
    return f"echo {name} >> {shlex.quote(str(log))}; {body}".rstrip("; ")


def _plan_of(*planned: PlannedGate) -> GatePlan:
    return GatePlan(script=None, gates=planned, why_unavailable=None)


def _plan(*entries: tuple[str, str, float]) -> GatePlan:
    return _plan_of(*(PlannedGate(n, c, ceiling) for n, c, ceiling in entries))


def _run(
    plan: GatePlan,
    repo: Path,
    tokens: list[str] | None = None,
    *,
    touched: frozenset[str] = frozenset(),
    hook_rewrite: gate_autofix.HookRewritePolicy = gate_autofix.HookRewritePolicy.PARK,
    autofix_first: bool | None = None,
) -> GateFailure | None:
    # ``None`` omits the keyword, so the default path is exercised as callers use it.
    extra = {} if autofix_first is None else {"autofix_first": autofix_first}
    return run_cycle_gates(
        plan,
        worktree=repo,
        review_artifacts=frozenset(),
        scope=_SCOPE,
        tokens=tokens if tokens is not None else [],
        touched=touched,
        hook_rewrite=hook_rewrite,
        **extra,
    )


def _cycle_edit(repo: Path) -> None:
    """Simulate an unformatted cycle edit of the tracked file."""
    (repo / "tracked.py").write_text("x   =   1\n", encoding="utf-8")


def _tracked(repo: Path) -> str:
    return (repo / "tracked.py").read_text(encoding="utf-8")


def _fmt_plan(*later: PlannedGate) -> GatePlan:
    return _plan_of(PlannedGate("fmt", _FMT_CHECK, _CEILING, _FMT_FIX), *later)


# ---------------------------------------------------------------------------
# Planner
# ---------------------------------------------------------------------------


class TestResolver:
    def test_probe_order_first_hit_wins(self, repo: Path, state: Path) -> None:
        home = PrepPrStateStub(Path.home() / ".claude" / "scripts", state)
        scripts = PrepPrStateStub(repo / "scripts", state)
        claude = PrepPrStateStub(repo / ".claude" / "scripts", state)

        assert resolve_prep_pr_state(repo) == claude.script
        claude.script.unlink()
        assert resolve_prep_pr_state(repo) == scripts.script
        scripts.script.unlink()
        assert resolve_prep_pr_state(repo) == home.script

    def test_stale_first_hit_is_not_skipped(self, repo: Path, state: Path) -> None:
        stale = repo / ".claude" / "scripts" / "prep_pr_state.py"
        stale.parent.mkdir(parents=True)
        stale.write_text("print('no timeout subcommand')\n", encoding="utf-8")
        PrepPrStateStub(Path.home() / ".claude" / "scripts", state)

        with pytest.raises(GateUnavailableError, match="STALE"):
            resolve_prep_pr_state(repo)
        plan = plan_cycle_gates(repo, _SCOPE)
        assert plan.why_unavailable is not None
        assert "STALE" in plan.why_unavailable

    def test_missing_script_lists_probed_paths_and_starts_nothing(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _no_popen(*_a: object, **_k: object) -> None:
            raise AssertionError

        monkeypatch.setattr(subprocess, "Popen", _no_popen)

        plan = plan_cycle_gates(repo, _SCOPE)

        assert plan.script is None
        assert plan.why_unavailable is not None
        for probe in (".claude/scripts/", "scripts/", "~/.claude/scripts/"):
            assert probe in plan.why_unavailable

    def test_resolver_matches_the_prep_pr_fence(self) -> None:
        fence = _fence_after(PREP_PR_PATH, RESOLVER_ANCHOR)
        loop = re.search(r"for candidate in (.+?); do", fence)
        assert loop is not None
        prose = [c.strip('"') for c in loop.group(1).split()]
        assert prose == [
            *gates.REPO_SCRIPT_CANDIDATES,
            "$HOME/.claude/scripts/prep_pr_state.py",
        ]
        assert f"grep -q '{gates.STALE_MARKER}'" in fence


class TestPlanner:
    def test_happy_path_pins_gates_and_ceilings(
        self, repo: Path, home_stub: PrepPrStateStub
    ) -> None:
        home_stub.gates(("lint", "ruff check .", 30), ("test", "pytest", 120.5))

        plan = plan_cycle_gates(repo, _SCOPE)

        assert plan.why_unavailable is None
        assert plan.script == home_stub.script
        assert plan.gates == (
            PlannedGate("lint", "ruff check .", 30),
            PlannedGate("test", "pytest", 120.5),
        )
        assert home_stub.calls() == [
            "detect-gates",
            "gate-timeout lint",
            "gate-timeout test",
        ]
        frozen: Any = plan
        with pytest.raises(dataclasses.FrozenInstanceError):
            frozen.script = None

    def test_detector_and_ceiling_launches_run_without_the_worker_scratch_vars(
        self,
        repo: Path,
        state: Path,
        home_stub: PrepPrStateStub,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        scratch = state / "scratch"
        scratch.mkdir()
        for name in gates._WORKER_SCRATCH_VARS:
            monkeypatch.setenv(name, str(scratch))
        envs: list[dict[str, str]] = []
        real_popen = subprocess.Popen

        def _spy(argv: list[str], *args: Any, **kwargs: Any) -> Any:
            envs.append(kwargs["env"])
            return real_popen(argv, *args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", _spy)
        home_stub.gates(("lint", "true", 30))

        plan = plan_cycle_gates(repo, _SCOPE)

        assert plan.why_unavailable is None
        assert len(envs) >= 2
        for env in envs:
            assert not [n for n in gates._WORKER_SCRATCH_VARS if n in env]

    def test_zero_gates_is_a_plan_not_unavailable(
        self, repo: Path, home_stub: PrepPrStateStub
    ) -> None:
        plan = plan_cycle_gates(repo, _SCOPE)

        assert plan.gates == ()
        assert plan.why_unavailable is None

    @pytest.mark.parametrize(
        ("overrides", "needle"),
        [
            ({"detect_exit": 3}, "exit"),
            ({"detect_raw": "not json"}, "JSON"),
            ({"detect_raw": json.dumps({"gates": [{"name": "a"}]})}, "malformed"),
            (
                {"detect_raw": json.dumps({"gates": [{"name": "", "command": "x"}]})},
                "malformed",
            ),
            ({"detect_raw": json.dumps({"gates": "nope"})}, "malformed"),
        ],
    )
    def test_detector_failures_are_unavailable(
        self,
        repo: Path,
        home_stub: PrepPrStateStub,
        caplog: pytest.LogCaptureFixture,
        overrides: dict[str, object],
        needle: str,
    ) -> None:
        home_stub.set(**overrides)

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            plan = plan_cycle_gates(repo, _SCOPE)

        assert plan.why_unavailable is not None
        assert needle in plan.why_unavailable
        warned = [r.getMessage() for r in caplog.records]
        assert any(
            "codex_fix_gates_unavailable" in m and "ticket=T-1" in m and "cycle=1" in m
            for m in warned
        )

    @pytest.mark.parametrize(
        "raw",
        [
            json.dumps({}),
            json.dumps({"foreground_ceiling_s": "5"}),
            json.dumps({"foreground_ceiling_s": True}),
            json.dumps({"foreground_ceiling_s": 0}),
            json.dumps({"foreground_ceiling_s": -4}),
            "garbage",
        ],
    )
    def test_bad_ceiling_is_unavailable(
        self, repo: Path, home_stub: PrepPrStateStub, raw: str
    ) -> None:
        home_stub.gates(("lint", "true", 1))
        home_stub.set(ceiling_raw=raw)

        assert plan_cycle_gates(repo, _SCOPE).why_unavailable is not None

    def test_ceiling_lookup_failure_is_unavailable(
        self, repo: Path, home_stub: PrepPrStateStub
    ) -> None:
        home_stub.gates(("lint", "true", 1))
        home_stub.set(ceiling_exit=1)

        assert plan_cycle_gates(repo, _SCOPE).why_unavailable is not None

    def test_popen_oserror_is_unavailable(
        self, repo: Path, home_stub: PrepPrStateStub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(*_a: object, **_k: object) -> None:
            msg = "no exec"
            raise OSError(msg)

        monkeypatch.setattr(subprocess, "Popen", _boom)

        plan = plan_cycle_gates(repo, _SCOPE)

        assert plan.why_unavailable is not None
        assert "no exec" in plan.why_unavailable

    def test_detect_gates_autofix_is_carried_on_the_planned_gate(
        self, repo: Path, home_stub: PrepPrStateStub
    ) -> None:
        home_stub.set(
            gates=[
                {
                    "name": "ruff-format",
                    "command": "ruff format --check .",
                    "autofix": "uv run ruff format .",
                },
                {"name": "lint", "command": "ruff check ."},
            ],
            ceilings={"ruff-format": 30, "lint": 30},
        )

        plan = plan_cycle_gates(repo, _SCOPE)

        assert plan.why_unavailable is None
        assert plan.gates == (
            PlannedGate(
                "ruff-format", "ruff format --check .", 30, "uv run ruff format ."
            ),
            PlannedGate("lint", "ruff check .", 30),
        )

    @pytest.mark.parametrize("bad", [7, "", "   ", ["a"], {"a": 1}, True])
    def test_malformed_detect_gates_autofix_is_none_not_unavailable(
        self, repo: Path, home_stub: PrepPrStateStub, bad: object
    ) -> None:
        home_stub.set(
            gates=[{"name": "fmt", "command": "true", "autofix": bad}],
            ceilings={"fmt": 5},
        )

        plan = plan_cycle_gates(repo, _SCOPE)

        assert plan.why_unavailable is None
        assert plan.gates == (PlannedGate("fmt", "true", 5),)

    def test_config_declared_autofix_fills_a_gate_that_has_none(
        self, repo: Path, home_stub: PrepPrStateStub
    ) -> None:
        _write_project_config(repo, "quality_gates:\n  autofix:\n    fmt: fix-it\n")
        home_stub.gates(("fmt", "true", 5), ("lint", "true", 5))

        plan = plan_cycle_gates(repo, _SCOPE)

        assert [g.autofix for g in plan.gates] == ["fix-it", None]

    def test_detect_gates_autofix_wins_over_the_config(
        self, repo: Path, home_stub: PrepPrStateStub
    ) -> None:
        _write_project_config(
            repo, "quality_gates:\n  autofix:\n    fmt: from-config\n"
        )
        home_stub.set(
            gates=[{"name": "fmt", "command": "true", "autofix": "from-detect"}],
            ceilings={"fmt": 5},
        )

        plan = plan_cycle_gates(repo, _SCOPE)

        assert plan.gates[0].autofix == "from-detect"

    def test_ecosystem_default_lint_autofix_is_adopted_on_the_planned_gate(
        self, repo: Path, home_stub: PrepPrStateStub
    ) -> None:
        """#3421 decision: an ecosystem-default ``--fix`` is adopted, not dropped.

        ``prep_pr_state.py detect-gates`` emits ``uv run ruff check --fix .`` for
        its ecosystem-default ``ruff`` gate. The fix loop accepts it, fenced by
        the touched set, the no-delete rule and a green re-check.
        """
        home_stub.set(
            gates=[
                {
                    "name": "ruff",
                    "command": "uv run ruff check .",
                    "autofix": "uv run ruff check --fix .",
                }
            ],
            ceilings={"ruff": 30},
        )

        plan = plan_cycle_gates(repo, _SCOPE)

        assert plan.why_unavailable is None
        assert plan.gates == (
            PlannedGate("ruff", "uv run ruff check .", 30, "uv run ruff check --fix ."),
        )

    def test_config_key_naming_no_detected_gate_is_ignored(
        self, repo: Path, home_stub: PrepPrStateStub
    ) -> None:
        _write_project_config(repo, "quality_gates:\n  autofix:\n    ghost: boo\n")
        home_stub.gates(("fmt", "true", 5))

        plan = plan_cycle_gates(repo, _SCOPE)

        assert plan.gates == (PlannedGate("fmt", "true", 5),)

    def test_non_utf8_project_config_gives_no_autofix_not_unavailable(
        self, repo: Path, home_stub: PrepPrStateStub, caplog: pytest.LogCaptureFixture
    ) -> None:
        config = repo / ".claude" / "project-config.yaml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_bytes(b"\xff\xfe\x00quality_gates")
        home_stub.gates(("fmt", "true", 5))

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            plan = plan_cycle_gates(repo, _SCOPE)

        assert plan.why_unavailable is None
        assert plan.gates[0].autofix is None
        assert not [r for r in caplog.records if "gates_unavailable" in r.getMessage()]


def _write_project_config(repo: Path, text: str) -> None:
    config = repo / ".claude" / "project-config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(text, encoding="utf-8")


def _rendezvous_body(mine: Path, other: Path, result: Path, other_result: Path) -> str:
    """Publish ``$TMPDIR``, wait (bounded) for *other*'s, record if it is alive.

    A second barrier keeps both gates running until each has looked, so neither
    dir can be removed before its sibling checked it.
    """
    q = shlex.quote
    wait = (
        "i=0; while [ ! -s {f} ] && [ $i -lt " + str(_RENDEZVOUS_POLLS) + " ]; "
        "do sleep " + str(_RENDEZVOUS_SLEEP_S) + "; i=$((i+1)); done; "
    )
    done = q(str(result) + ".done")
    other_done = q(str(other_result) + ".done")
    return (
        f'printf %s "$TMPDIR" > {q(str(mine) + ".tmp")} '
        f"&& mv {q(str(mine) + '.tmp')} {q(str(mine))}; "
        + wait.format(f=q(str(other)))
        + f'if [ -d "$(cat {q(str(other))})" ]; then echo alive > {q(str(result))}; '
        f"else echo dead > {q(str(result))}; fi; echo x > {done}; "
        + wait.format(f=other_done)
        + "true"
    )


def _recording_watch(monkeypatch: pytest.MonkeyPatch, error: Exception) -> list[str]:
    """Make ``_run_watched`` record its ``TMPDIR`` (which must exist), then raise."""
    seen: list[str] = []

    def _wrapper(argv: Any, **kwargs: Any) -> Any:
        tmpdir = kwargs["env"]["TMPDIR"]
        assert Path(tmpdir).is_dir()
        seen.append(tmpdir)
        raise error

    monkeypatch.setattr(gates, "_run_watched", _wrapper)
    return seen


class TestGateScratch:
    """Each gate subprocess gets its own private scratch dir (#3646)."""

    def test_two_concurrent_runs_for_different_worktrees_get_distinct_scratch_dirs(
        self, repo: Path, state: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        repo_b = make_git_repo("gates-wt-b")
        files = {n: state / f"{n}.dir" for n in "ab"}
        results = {n: state / f"{n}.result" for n in "ab"}
        failures: dict[str, GateFailure | None] = {}

        def _go(name: str, worktree: Path, other: str) -> None:
            body = _rendezvous_body(
                files[name], files[other], results[name], results[other]
            )
            failures[name] = _run(_plan((name, body, _CEILING)), worktree)

        threads = [
            threading.Thread(target=_go, args=("a", repo, "b")),
            threading.Thread(target=_go, args=("b", repo_b, "a")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=_THREAD_JOIN_S)

        assert not any(t.is_alive() for t in threads)
        assert failures == {"a": None, "b": None}
        dirs = {n: Path(f.read_text(encoding="utf-8")) for n, f in files.items()}
        assert dirs["a"] != dirs["b"]
        for name, worktree in (("a", repo), ("b", repo_b)):
            assert results[name].read_text(encoding="utf-8").strip() == "alive"
            assert not dirs[name].is_relative_to(worktree)
            assert not dirs[name].is_relative_to(Path.home())
            assert not dirs[name].exists()

    def test_scratch_removed_after_a_red_gate(
        self, repo: Path, scratch_root: Path
    ) -> None:
        body = 'echo junk > "$TMPDIR/junk.txt"; exit 1'

        failure = _run(_plan(("t", body, _CEILING)), repo)

        assert failure is not None
        assert failure.kind == "red"
        assert list(scratch_root.iterdir()) == []

    def test_scratch_removed_after_a_dirtied_gate(
        self, repo: Path, scratch_root: Path
    ) -> None:
        body = 'echo junk > "$TMPDIR/junk.txt"; echo y >> tracked.py'

        failure = _run(_plan(("t", body, _CEILING)), repo)

        assert failure is not None
        assert failure.kind == "dirtied"
        assert list(scratch_root.iterdir()) == []

    def test_scratch_removed_after_a_green_gate(
        self, repo: Path, scratch_root: Path
    ) -> None:
        body = 'echo junk > "$TMPDIR/junk.txt"'

        assert _run(_plan(("t", body, _CEILING)), repo) is None
        assert list(scratch_root.iterdir()) == []

    def test_scratch_removed_when_the_watch_raises(
        self, repo: Path, scratch_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = _recording_watch(monkeypatch, RuntimeError("torn down"))

        with pytest.raises(RuntimeError, match="torn down"):
            _run(_plan(("t", "true", _CEILING)), repo)

        assert len(seen) == 1
        assert not Path(seen[0]).exists()
        assert list(scratch_root.iterdir()) == []

    def test_scratch_removed_when_the_start_fails_with_oserror(
        self, repo: Path, scratch_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = _recording_watch(monkeypatch, OSError("no exec"))

        failure = _run(_plan(("t", "true", _CEILING)), repo)

        assert failure is not None
        assert failure.kind == "unavailable"
        assert len(seen) == 1
        assert list(scratch_root.iterdir()) == []

    def test_no_usable_scratch_root_is_unavailable(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            gates, "_SCRATCH_ROOT_CANDIDATES", (str(tmp_path / "missing"),)
        )
        real_popen = subprocess.Popen

        def _no_gate_popen(argv: list[str], *args: Any, **kwargs: Any) -> Any:
            if argv[0] == "sh":
                raise AssertionError
            return real_popen(argv, *args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", _no_gate_popen)

        failure = _run(_plan(("t", "true", _CEILING)), repo)

        assert failure is not None
        assert failure.kind == "unavailable"
        assert failure.why is not None
        assert "could not be started" in failure.why

    def test_scratch_leftover_logs_a_warning(
        self,
        repo: Path,
        scratch_root: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        real_rmtree = shutil.rmtree
        monkeypatch.setattr(shutil, "rmtree", lambda *_a, **_k: None)

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            assert _run(_plan(("leaky", "true", _CEILING)), repo) is None

        left = list(scratch_root.iterdir())
        try:
            assert len(left) == 1
            messages = [r.getMessage() for r in caplog.records]
            assert any(
                "codex_fix_gate_scratch_leftover" in m
                and "gate=leaky" in m
                and str(left[0]) in m
                and _SCRATCH_PREFIX in m
                for m in messages
            )
        finally:
            real_rmtree(left[0], ignore_errors=True)

    def test_scratch_dir_is_private(self, repo: Path, state: Path) -> None:
        seen = state / "mode.txt"
        body = f'ls -ld "$TMPDIR" | cut -c1-10 > {shlex.quote(str(seen))}'

        assert _run(_plan(("t", body, _CEILING)), repo) is None
        assert seen.read_text(encoding="utf-8").strip() == "drwx------"


class TestScratchRoot:
    """The root is picked from POSIX fallbacks, never the process env (#3646)."""

    def test_default_candidates_are_the_posix_fallbacks(self) -> None:
        assert _REAL_SCRATCH_ROOTS == ("/tmp", "/var/tmp", "/usr/tmp")

    def test_ignores_inherited_tmp_vars(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in gates._WORKER_SCRATCH_VARS:
            monkeypatch.setenv(name, str(repo / ".cw" / "tmp"))
        monkeypatch.setattr(gates, "_SCRATCH_ROOT_CANDIDATES", _REAL_SCRATCH_ROOTS)

        root = gates._scratch_root()

        assert root in _REAL_SCRATCH_ROOTS
        assert not Path(root).is_relative_to(repo)
        assert not Path(root).is_relative_to(Path.home())

    def test_skips_a_candidate_that_is_not_a_writable_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        a_file = tmp_path / "file"
        a_file.write_text("x", encoding="utf-8")

        for bad in (a_file, tmp_path / "nope"):
            monkeypatch.setattr(
                gates, "_SCRATCH_ROOT_CANDIDATES", (str(bad), str(real_dir))
            )
            assert gates._scratch_root() == str(real_dir)

    def test_skips_a_directory_that_is_not_writable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        locked = tmp_path / "locked"
        locked.mkdir()
        locked.chmod(0o500)
        try:
            if os.access(locked, os.W_OK):
                pytest.skip("directory permissions are not enforced (root)")
            monkeypatch.setattr(
                gates, "_SCRATCH_ROOT_CANDIDATES", (str(locked), str(real_dir))
            )

            assert gates._scratch_root() == str(real_dir)
        finally:
            locked.chmod(0o700)

    def test_no_candidate_raises_oserror(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for candidates in ((), (str(tmp_path / "nope"),)):
            monkeypatch.setattr(gates, "_SCRATCH_ROOT_CANDIDATES", candidates)
            with pytest.raises(OSError, match="scratch"):
                gates._scratch_root()


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


class TestGateEnv:
    def test_scrubs_the_scratch_trio_and_git_vars_and_keeps_the_rest(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in gates._WORKER_SCRATCH_VARS:
            monkeypatch.setenv(name, "/wt/.cw/tmp")
        monkeypatch.setenv("GIT_DIR", "/elsewhere/.git")
        monkeypatch.setenv("CW_GATE_ENV_MARKER", "kept")

        env = gates._gate_env()

        assert set(gates._WORKER_SCRATCH_VARS) == {"TMPDIR", "TMP", "TEMP"}
        assert not [n for n in gates._WORKER_SCRATCH_VARS if n in env]
        assert not [k for k in env if k.startswith("GIT_")]
        assert env["CW_GATE_ENV_MARKER"] == "kept"
        assert "PATH" in env
        assert env == {
            k: v
            for k, v in os.environ.items()
            if k not in gates._WORKER_SCRATCH_VARS and not k.startswith("GIT_")
        }

    @pytest.mark.parametrize("name", gates._WORKER_SCRATCH_VARS)
    def test_each_scratch_var_is_scrubbed_independently(
        self, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        for other in gates._WORKER_SCRATCH_VARS:
            monkeypatch.delenv(other, raising=False)
        monkeypatch.setenv(name, "/wt/.cw/tmp")

        assert name not in gates._gate_env()

    def test_leaves_the_parent_environment_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in gates._WORKER_SCRATCH_VARS:
            monkeypatch.setenv(name, "/wt/.cw/tmp")

        gates._gate_env()

        for name in gates._WORKER_SCRATCH_VARS:
            assert os.environ[name] == "/wt/.cw/tmp"

    def test_without_parent_scratch_vars_is_unchanged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in gates._WORKER_SCRATCH_VARS:
            monkeypatch.delenv(name, raising=False)

        env = gates._gate_env()

        assert not [n for n in gates._WORKER_SCRATCH_VARS if n in env]


class TestRunner:
    def test_green_plan_runs_in_order_in_the_worktree(
        self, repo: Path, state: Path
    ) -> None:
        log = state / "ran.log"
        plan = _plan(
            ("a", _log_cmd(log, "a", "pwd >> " + shlex.quote(str(log))), _CEILING),
            ("b", _log_cmd(log, "b"), _CEILING),
        )

        assert _run(plan, repo) is None

        lines = log.read_text(encoding="utf-8").splitlines()
        assert lines[0] == "a"
        assert os.path.realpath(lines[1]) == os.path.realpath(repo)
        assert lines[2] == "b"

    def test_red_gate_fails_fast_with_exit_code_and_tail(
        self, repo: Path, state: Path
    ) -> None:
        log = state / "ran.log"
        plan = _plan(
            ("lint", "echo boom; exit 7", _CEILING),
            ("test", _log_cmd(log, "test"), _CEILING),
        )

        failure = _run(plan, repo)

        assert failure is not None
        assert (failure.kind, failure.gate, failure.exit_code) == ("red", "lint", 7)
        assert "boom" in failure.output
        assert not log.exists()

    def test_red_gate_keeps_full_output_beyond_the_tail_out_of_repr(
        self, repo: Path
    ) -> None:
        command = "seq 1 60; echo full-first-line-xyz >&2; exit 1"
        plan = _plan(("lint", command, _CEILING))

        failure = _run(plan, repo)

        assert failure is not None
        assert failure.kind == "red"
        lines = failure.full_output.splitlines()
        assert lines[0] == "1"
        assert "full-first-line-xyz" in lines
        assert "\n1\n" not in f"\n{failure.output}\n"
        assert "full_output" not in repr(failure)

    def test_unavailable_plan_starts_nothing(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _no_popen(*_a: object, **_k: object) -> None:
            raise AssertionError

        monkeypatch.setattr(subprocess, "Popen", _no_popen)

        failure = _run(GatePlan.unavailable("script STALE"), repo)

        assert failure is not None
        assert failure.kind == "unavailable"
        assert failure.why == "script STALE"

    def test_popen_oserror_is_unavailable(
        self, repo: Path, scratch_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_popen = subprocess.Popen

        def _boom(argv: list[str], *args: Any, **kwargs: Any) -> Any:
            if argv[0] == "sh":
                msg = "cannot exec sh"
                raise OSError(msg)
            return real_popen(argv, *args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", _boom)

        failure = _run(_plan(("a", "true", _CEILING)), repo)

        assert failure is not None
        assert failure.kind == "unavailable"
        assert failure.why is not None
        assert "cannot exec sh" in failure.why
        assert not list(scratch_root.iterdir())

    def test_zero_gates_warns_and_tokens_once(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        tokens: list[str] = []

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            assert _run(_plan(), repo, tokens) is None
            assert _run(_plan(), repo, tokens) is None

        assert tokens == [_NONE_FRICTION]
        assert any(_NONE_FRICTION in r.getMessage() for r in caplog.records)

    def test_modified_tracked_file_is_dirtied(self, repo: Path) -> None:
        failure = _run(_plan(("fmt", "echo y >> tracked.py", _CEILING)), repo)

        assert failure is not None
        assert (failure.kind, failure.gate) == ("dirtied", "fmt")

    def test_untracked_file_is_dirtied(self, repo: Path) -> None:
        failure = _run(_plan(("gen", "echo y > generated.txt", _CEILING)), repo)

        assert failure is not None
        assert failure.kind == "dirtied"

    def test_edit_to_a_file_the_cycle_already_changed_is_dirtied(
        self, repo: Path
    ) -> None:
        (repo / "cycle.py").write_text("a = 1\n", encoding="utf-8")

        failure = _run(_plan(("fmt", "echo b = 2 >> cycle.py", _CEILING)), repo)

        assert failure is not None
        assert failure.kind == "dirtied"

    def test_gitignored_artifact_stays_green(self, repo: Path) -> None:
        assert _run(_plan(("cov", "echo x > .coverage", _CEILING)), repo) is None

    def test_gate_runs_in_a_private_scratch_dir(
        self,
        repo: Path,
        state: Path,
        scratch_root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        inherited = state / "scratch"
        inherited.mkdir()
        for name in gates._WORKER_SCRATCH_VARS:
            monkeypatch.setenv(name, str(inherited))
        seen = state / "seen.txt"
        body = (
            f'printf \'%s,%s,%s,\' "${{TMPDIR-UNSET}}" "${{TMP-UNSET}}" '
            f'"${{TEMP-UNSET}}" > {shlex.quote(str(seen))}; '
            f'if [ -d "$TMPDIR" ]; then printf yes >> {shlex.quote(str(seen))}; '
            f"else printf no >> {shlex.quote(str(seen))}; fi"
        )

        assert _run(_plan(("env", body, _CEILING)), repo) is None

        tmpdir, tmp, temp, existed = seen.read_text(encoding="utf-8").split(",")
        assert tmpdir == tmp == temp
        assert tmpdir not in ("", "UNSET", str(inherited))
        assert Path(tmpdir).parent == scratch_root
        assert Path(tmpdir).name.startswith(_SCRATCH_PREFIX)
        assert existed == "yes"
        assert not Path(tmpdir).is_relative_to(repo)
        assert not Path(tmpdir).is_relative_to(Path.home())
        assert not Path(tmpdir).exists()

    def test_a_dirty_cycle_that_a_gate_leaves_alone_stays_green(
        self, repo: Path
    ) -> None:
        (repo / "cycle.py").write_text("a = 1\n", encoding="utf-8")

        assert _run(_plan(("noop", "true", _CEILING)), repo) is None

    def test_output_secrets_are_withheld(self, repo: Path) -> None:
        failure = _run(
            _plan(("t", "echo API_TOKEN=abc123xyz; echo visible; exit 1", _CEILING)),
            repo,
        )

        assert failure is not None
        assert "abc123xyz" not in failure.output
        assert "visible" in failure.output


class TestBreachText:
    def test_positional_construction_is_a_type_error(self) -> None:
        """#3377: seven same-typed-ish fields are keyword-only."""
        args: tuple[object, ...] = ("red", "lint", "ruff", 4, 1.0, "tail", None)
        build: Callable[..., object] = GateFailure

        with pytest.raises(TypeError):
            build(*args)

    def test_red(self) -> None:
        failure = GateFailure(
            kind="red",
            gate="lint",
            command="ruff",
            exit_code=4,
            seconds=1.0,
            output="tail text",
            why=None,
        )

        breach = gate_failure_breach(failure, 2)

        assert breach.reason == CODEX_FIX_GATE_FAILED
        assert breach.restorable is True
        assert "lint" in breach.details
        assert "exit code 4" in breach.details
        assert "tail text" in breach.details
        assert "Nothing was committed" in breach.details
        assert LEFT_STAGED_HINT in breach.recovery_hint

    def test_dirtied(self) -> None:
        failure = GateFailure(
            kind="dirtied",
            gate="fmt",
            command="ruff format",
            exit_code=0,
            seconds=1.0,
            output="",
            why=None,
        )

        breach = gate_failure_breach(failure, 1)

        assert "gate dirtied the worktree" in breach.details
        assert "fmt" in breach.details
        assert LEFT_STAGED_HINT in breach.recovery_hint

    def test_unavailable(self) -> None:
        failure = GateFailure(
            kind="unavailable",
            gate="",
            command="",
            exit_code=None,
            seconds=0.0,
            output="",
            why="script STALE",
        )

        breach = gate_failure_breach(failure, 1)

        assert "could not be run" in breach.details
        assert "script STALE" in breach.details
        assert breach.reason == CODEX_FIX_GATE_FAILED


# ---------------------------------------------------------------------------
# Slow-gate signal (R18, R21): signal only, never killed
# ---------------------------------------------------------------------------


def _forbid_kill(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no(*_a: object, **_k: object) -> None:
        msg = "a kill API was called"
        raise AssertionError(msg)

    for name in ("kill", "terminate", "send_signal"):
        monkeypatch.setattr(subprocess.Popen, name, _no)
    monkeypatch.setattr(os, "kill", _no)
    monkeypatch.setattr(os, "killpg", _no)


class TestSlowGate:
    def test_slow_green_gate_signals_once_and_finishes(
        self,
        repo: Path,
        state: Path,
        slow_events: list[tuple],
        hold_clock: HoldClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _forbid_kill(monkeypatch)
        marker = state / "done"
        cmd = hold_clock.hold.shell(f"echo done > {shlex.quote(str(marker))}")

        assert _run(_plan(("slow", cmd, _SLOW_CEILING)), repo) is None

        assert marker.exists()
        assert len(slow_events) == 1
        _etype, payload, _corr = slow_events[0]
        assert payload["ticket_id"] == "T-1"
        assert payload["client"] == "test"
        assert payload["session_id"] == "s-1"
        assert payload["cycle"] == 1
        assert payload["gate"] == "slow"
        assert payload["elapsed_s"] >= _SLOW_CEILING
        assert payload["elapsed_s"] == hold_clock.step
        assert payload["ceiling_s"] == _SLOW_CEILING
        assert hold_clock.total_held_reads >= hold_clock.polls

    def test_slow_red_gate_keeps_its_real_exit_code(
        self,
        repo: Path,
        slow_events: list[tuple],
        hold_clock: HoldClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _forbid_kill(monkeypatch)

        failure = _run(
            _plan(("slow", hold_clock.hold.shell("exit 3"), _SLOW_CEILING)), repo
        )

        assert len(slow_events) == 1
        assert failure is not None
        assert (failure.kind, failure.exit_code) == ("red", 3)

    def test_fast_gate_emits_nothing(
        self, repo: Path, slow_events: list[tuple]
    ) -> None:
        assert _run(_plan(("fast", "true", _CEILING)), repo) is None
        assert slow_events == []

    def test_one_event_per_slow_gate(
        self,
        repo: Path,
        slow_events: list[tuple],
        hold_clock: HoldClock,
    ) -> None:
        cmd = hold_clock.hold.shell()

        assert (
            _run(_plan(("a", cmd, _SLOW_CEILING), ("b", cmd, _SLOW_CEILING)), repo)
            is None
        )

        assert [e[1]["gate"] for e in slow_events] == ["a", "b"]

    def test_slow_detector_and_ceiling_lookup_signal(
        self,
        repo: Path,
        home_stub: PrepPrStateStub,
        slow_events: list[tuple],
        hold_clock: HoldClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(gates, "SLOW_HELPER_SECONDS", 0.1)
        home_stub.gates(("lint", "true", 5))
        home_stub.set(detect_hold=hold_clock.hold.config())

        plan = plan_cycle_gates(repo, _SCOPE)

        assert plan.gates == (PlannedGate("lint", "true", 5),)
        assert [e[1]["gate"] for e in slow_events] == ["detect-gates"]

        slow_events.clear()
        home_stub.set(detect_hold=None, ceiling_hold=hold_clock.hold.config())

        plan = plan_cycle_gates(repo, _SCOPE)

        assert plan.gates == (PlannedGate("lint", "true", 5),)
        assert [e[1]["gate"] for e in slow_events] == ["gate-timeout lint"]

    def test_a_failed_emit_never_changes_the_outcome(
        self,
        repo: Path,
        hold_clock: HoldClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        calls = {"n": 0}

        def _fail(*_a: object, **_k: object) -> None:
            calls["n"] += 1
            msg = "inbox unwritable"
            raise OSError(msg)

        monkeypatch.setattr(gates, "record_event", _fail)

        outcome = _run(_plan(("slow", hold_clock.hold.shell(), _SLOW_CEILING)), repo)

        assert outcome is None
        assert calls["n"] == 1

    def test_source_never_names_a_kill_mechanism(self) -> None:
        source = Path(gates.__file__).read_text(encoding="utf-8")
        for banned in (
            "killpg",
            "SIGKILL",
            "SIGTERM",
            "start_new_session",
            ".kill(",
            ".terminate(",
        ):
            assert banned not in source

    def test_teardown_sends_the_child_no_signal(
        self,
        repo: Path,
        state: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _forbid_kill(monkeypatch)
        # Collect the children so the test can wait on them: an unwaited Popen
        # warns at garbage collection (#4350). wait() sends no signal, so the
        # claim this test makes still holds.
        real_popen = subprocess.Popen
        children: list[Any] = []

        def _spy(argv: list[str], *args: Any, **kwargs: Any) -> Any:
            proc = real_popen(argv, *args, **kwargs)
            children.append(proc)
            return proc

        monkeypatch.setattr(subprocess, "Popen", _spy)
        hold = Hold(state)
        marker = state / "survivor"
        cmd = hold.shell(f"echo alive > {shlex.quote(str(marker))}")
        real = gates._stream_new
        ticks = {"n": 0}

        def _interrupt(*args: object, **kwargs: object) -> object:
            ticks["n"] += 1
            if ticks["n"] == _INTERRUPT_TICK:
                raise KeyboardInterrupt
            return real(*args, **kwargs)

        monkeypatch.setattr(gates, "_stream_new", _interrupt)

        try:
            with pytest.raises(KeyboardInterrupt):
                _run(_plan(("sleeper", cmd, _CEILING)), repo)

            # The child must pass its start-of-hold ``rm -f RELEASE`` before the
            # release is touched, or it would delete the release and hang.
            assert wait_for_path(hold.marker)
            hold.release.touch()
            assert wait_for_path(marker)
        finally:
            hold.release.touch()
            for child in children:
                child.wait(timeout=90)
        assert marker.exists()


class TestOutputStreaming:
    def test_output_is_logged_while_the_gate_runs_at_warning(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        cmd = "echo early; sleep 0.5; echo late"

        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            assert _run(_plan(("chatty", cmd, _CEILING)), repo) is None

        out = [r for r in caplog.records if "codex_gate_output" in r.getMessage()]
        early = next(r for r in out if r.getMessage().endswith("| early"))
        late = next(r for r in out if r.getMessage().endswith("| late"))
        assert late.created - early.created >= _MIN_OUTPUT_GAP_S
        assert early.levelno >= logging.WARNING
        assert late.levelno >= logging.WARNING
        summary = [r for r in caplog.records if "codex_fix_gate " in r.getMessage()]
        assert summary
        assert all(r.levelno >= logging.WARNING for r in summary)
        assert "gate=chatty" in summary[0].getMessage()
        assert "exit=0" in summary[0].getMessage()

    def test_a_warning_root_handler_emits_the_output_line(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The detached `cw codex run` job logs at WARNING (no -v), so an INFO
        # record would never reach .cw/codex_driver.log.
        handler = logging.StreamHandler()
        handler.setLevel(logging.WARNING)
        logger = logging.getLogger(_LOGGER)
        logger.addHandler(handler)
        try:
            _run(_plan(("chatty", "echo visible-line", _CEILING)), repo)
        finally:
            logger.removeHandler(handler)

        assert "codex_gate_output" in capsys.readouterr().err

    def test_trailing_partial_line_is_flushed(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            _run(_plan(("p", "printf tail-no-newline", _CEILING)), repo)

        assert any(r.getMessage().endswith("| tail-no-newline") for r in caplog.records)


# ---------------------------------------------------------------------------
# Declared autofix (#3412): fix, re-check the SAME gate, park only if it stays red
# ---------------------------------------------------------------------------


def _watched_oserror_for(monkeypatch: pytest.MonkeyPatch, label: str) -> list[str]:
    """Make ``_run_watched`` fail to start for *label* only; return the labels run."""
    real = gates._run_watched
    seen: list[str] = []

    def _wrapper(argv: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["gate"])
        if kwargs["gate"] == label:
            msg = "no exec"
            raise OSError(msg)
        return real(argv, **kwargs)

    monkeypatch.setattr(gates, "_run_watched", _wrapper)
    return seen


class TestAutofix:
    def test_red_gate_with_declared_autofix_is_fixed_and_rechecked(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _cycle_edit(repo)
        tokens: list[str] = []

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(_fmt_plan(), repo, tokens, touched=_TRACKED_TOUCHED)

        assert failure is None
        assert _tracked(repo) == "x = 1\n"
        assert tokens == [_AUTOFIXED_FRICTION]
        assert _autofix_outcomes(caplog) == ["applied"]

    def test_autofixed_token_appended_once_across_gates_and_cycles(
        self, repo: Path
    ) -> None:
        tokens: list[str] = []
        plan = _fmt_plan()

        _cycle_edit(repo)
        assert _run(plan, repo, tokens, touched=_TRACKED_TOUCHED) is None
        _cycle_edit(repo)
        assert _run(plan, repo, tokens, touched=_TRACKED_TOUCHED) is None

        assert tokens == [_AUTOFIXED_FRICTION]

    def test_non_format_red_gate_parks_unchanged_text(self, repo: Path) -> None:
        _cycle_edit(repo)
        cmd = "echo lint-went-wrong; exit 9"

        failure = _run(_plan(("lint", cmd, _CEILING)), repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert (failure.kind, failure.gate, failure.command) == ("red", "lint", cmd)
        assert failure.exit_code == 9
        assert "lint-went-wrong" in failure.output
        assert failure.why is None
        details = gate_failure_breach(failure, 1).details
        assert "exit code 9" in details
        assert "lint-went-wrong" in details
        assert "autofix" not in details.lower()

    def test_autofix_is_not_attempted_when_the_gate_cannot_start(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _cycle_edit(repo)
        seen = _watched_oserror_for(monkeypatch, "fmt")
        plan = _plan_of(PlannedGate("fmt", "true", _CEILING, "touch autofix-ran"))

        failure = _run(plan, repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert failure.kind == "unavailable"
        assert seen == ["fmt"]
        assert not (repo / "autofix-ran").exists()

    def test_autofix_is_not_attempted_for_a_dirtying_green_gate(
        self, repo: Path
    ) -> None:
        _cycle_edit(repo)
        plan = _plan_of(
            PlannedGate("fmt", "echo z >> tracked.py", _CEILING, "touch autofix-ran")
        )

        failure = _run(plan, repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert failure.kind == "dirtied"
        assert not (repo / "autofix-ran").exists()

    def test_autofix_is_not_attempted_when_the_red_check_rewrote_files(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _cycle_edit(repo)
        plan = _plan_of(
            PlannedGate(
                "fmt", "echo z >> tracked.py; exit 1", _CEILING, "touch autofix-ran"
            )
        )

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert (failure.kind, failure.exit_code) == ("red", 1)
        assert not (repo / "autofix-ran").exists()
        assert _autofix_outcomes(caplog) == ["skipped_tree_changed"]

    def test_autofix_declared_but_recheck_still_red_parks_with_original_output(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _cycle_edit(repo)
        before = staged_cycle_tree(repo, frozenset())
        plan = _plan_of(
            PlannedGate(
                "fmt",
                "echo CHECK-OUT; exit 1",
                _CEILING,
                f"echo AUTOFIX-OUT; {_FMT_FIX}",
            )
        )
        tokens: list[str] = []

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, tokens, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert (failure.kind, failure.exit_code) == ("red", 1)
        assert failure.output == "CHECK-OUT"
        assert "AUTOFIX-OUT" not in failure.output
        assert _tracked(repo) == "x   =   1\n"
        assert staged_cycle_tree(repo, frozenset()) == before
        assert tokens == []
        assert _autofix_outcomes(caplog) == ["reverted_red"]

    def test_autofix_nonzero_exit_reverts_and_parks_original(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _cycle_edit(repo)
        before = staged_cycle_tree(repo, frozenset())
        plan = _plan_of(PlannedGate("fmt", _FMT_CHECK, _CEILING, f"{_FMT_FIX}; exit 3"))

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert (failure.kind, failure.exit_code) == ("red", 1)
        assert _tracked(repo) == "x   =   1\n"
        assert staged_cycle_tree(repo, frozenset()) == before
        assert _autofix_outcomes(caplog) == ["reverted_failed"]

    def test_autofix_that_cannot_start_parks_original(
        self,
        repo: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _cycle_edit(repo)
        before = staged_cycle_tree(repo, frozenset())
        _watched_oserror_for(monkeypatch, "fmt:autofix")

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(_fmt_plan(), repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert (failure.kind, failure.exit_code) == ("red", 1)
        assert staged_cycle_tree(repo, frozenset()) == before
        assert _autofix_outcomes(caplog) == ["reverted_failed"]

    def test_autofix_that_changes_nothing_parks_original(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _cycle_edit(repo)
        plan = _plan_of(PlannedGate("fmt", _FMT_CHECK, _CEILING, "true"))

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert (failure.kind, failure.exit_code) == ("red", 1)
        assert _autofix_outcomes(caplog) == ["unchanged"]

    def test_no_declared_autofix_parks_as_today(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _cycle_edit(repo)
        seen = _watched_oserror_for(monkeypatch, "never")
        plan = _plan_of(PlannedGate("fmt", _FMT_CHECK, _CEILING))

        failure = _run(plan, repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert (failure.kind, failure.exit_code) == ("red", 1)
        assert seen == ["fmt"]

    def test_autofix_touching_other_path_is_reverted_and_not_committed(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        commit_tracked_file(repo, "other.py", "y = 1\n")
        _cycle_edit(repo)
        before = staged_cycle_tree(repo, frozenset())
        fix = f"{_FMT_FIX}; printf 'y = 2\\n' > other.py; touch new.py"
        plan = _plan_of(PlannedGate("fmt", _FMT_CHECK, _CEILING, fix))

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert (failure.kind, failure.exit_code) == ("red", 1)
        assert (repo / "other.py").read_text(encoding="utf-8") == "y = 1\n"
        assert not (repo / "new.py").exists()
        assert _tracked(repo) == "x   =   1\n"
        assert staged_cycle_tree(repo, frozenset()) == before
        assert _autofix_outcomes(caplog) == ["reverted_scope"]

    def test_autofix_within_touched_set_may_rewrite_several_touched_paths(
        self, repo: Path
    ) -> None:
        commit_tracked_file(repo, "other.py", "y = 1\n")
        _cycle_edit(repo)
        (repo / "other.py").write_text("y   =   1\n", encoding="utf-8")
        check = f"{_FMT_CHECK} && grep -q '^y = 1$' other.py"
        fix = f"{_FMT_FIX}; printf 'y = 1\\n' > other.py"
        plan = _plan_of(PlannedGate("fmt", check, _CEILING, fix))

        failure = _run(plan, repo, touched=frozenset({"tracked.py", "other.py"}))

        assert failure is None
        assert (repo / "other.py").read_text(encoding="utf-8") == "y = 1\n"

    def test_formatter_rewrite_is_not_dirtied(self, repo: Path) -> None:
        _cycle_edit(repo)
        plan = _fmt_plan(PlannedGate("second", "true", _CEILING))

        assert _run(plan, repo, touched=_TRACKED_TOUCHED) is None

    def test_later_gate_that_edits_files_is_still_dirtied_after_autofix(
        self, repo: Path
    ) -> None:
        _cycle_edit(repo)
        plan = _fmt_plan(PlannedGate("second", "echo z >> tracked.py", _CEILING))

        failure = _run(plan, repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert (failure.kind, failure.gate) == ("dirtied", "second")

    def test_later_red_gate_after_autofix_parks_with_unchanged_text(
        self, repo: Path
    ) -> None:
        _cycle_edit(repo)
        plan = _fmt_plan(PlannedGate("second", "echo SECOND-OUT; exit 4", _CEILING))

        failure = _run(plan, repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert (failure.kind, failure.gate, failure.exit_code) == ("red", "second", 4)
        assert failure.output == "SECOND-OUT"
        assert "autofix" not in gate_failure_breach(failure, 1).details.lower()
        assert _tracked(repo) == "x = 1\n"

    def test_autofix_is_signal_only_no_kill(
        self,
        repo: Path,
        slow_events: list[tuple],
        hold_clock: HoldClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _forbid_kill(monkeypatch)
        _cycle_edit(repo)
        fix = hold_clock.hold.shell(_FMT_FIX)
        plan = _plan_of(PlannedGate("fmt", _FMT_CHECK, _SLOW_CEILING, fix))

        failure = _run(plan, repo, touched=_TRACKED_TOUCHED)

        assert failure is None
        assert _tracked(repo) == "x = 1\n"
        assert [e[1]["gate"] for e in slow_events] == ["fmt:autofix"]

    def test_autofix_gate_and_recheck_each_get_a_private_scratch_dir(
        self,
        repo: Path,
        state: Path,
        scratch_root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        inherited = state / "inherited"
        inherited.mkdir()
        for name in gates._WORKER_SCRATCH_VARS:
            monkeypatch.setenv(name, str(inherited))
        seen_check = state / "seen_check.txt"
        seen_fix = state / "seen_fix.txt"
        check = f'echo "$TMPDIR" >> {shlex.quote(str(seen_check))}; {_FMT_CHECK}'
        fix = f'echo "$TMPDIR" >> {shlex.quote(str(seen_fix))}; {_FMT_FIX}'
        _cycle_edit(repo)
        plan = _plan_of(PlannedGate("fmt", check, _CEILING, fix))

        assert _run(plan, repo, touched=_TRACKED_TOUCHED) is None

        checks = seen_check.read_text(encoding="utf-8").splitlines()
        fixes = seen_fix.read_text(encoding="utf-8").splitlines()
        assert len(checks) == 2
        assert len(fixes) == 1
        dirs = [Path(d) for d in (*checks, *fixes)]
        assert len(set(dirs)) == 3
        for d in dirs:
            assert str(d) != str(inherited)
            assert d.parent == scratch_root
            assert not d.exists()

    def test_autofix_scratch_failure_reverts_and_keeps_the_original_failure(
        self,
        repo: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        real_root = gates._scratch_root
        calls: list[int] = []

        def _flaky_root() -> str:
            calls.append(1)
            if len(calls) > 1:
                msg = "scratch root vanished"
                raise OSError(msg)
            return real_root()

        monkeypatch.setattr(gates, "_scratch_root", _flaky_root)
        _cycle_edit(repo)
        before = _tracked(repo)

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(_fmt_plan(), repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert (failure.kind, failure.gate) == ("red", "fmt")
        assert _autofix_outcomes(caplog) == ["reverted_failed"]
        assert _tracked(repo) == before

    def _cafe_cycle(self, repo: Path) -> frozenset[str]:
        """Commit ``café.py``, edit it as a cycle would; return the measured set."""
        commit_tracked_file(repo, _CAFE, "z = 1\n")
        baseline = capture_cycle_baseline(repo)
        assert isinstance(baseline, CycleBaseline)
        (repo / _CAFE).write_text("z   =   1\n", encoding="utf-8")
        return frozenset(cycle_touched_paths(repo, baseline))

    def test_non_ascii_touched_path_is_matched_in_its_c_quoted_spelling(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """#3425: ``touched`` and the subset check share git's C-quoted spelling."""
        touched = self._cafe_cycle(repo)
        assert _CAFE_QUOTED in touched
        plan = _plan_of(PlannedGate("fmt", _CAFE_CHECK, _CEILING, _CAFE_FIX))

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, touched=touched)

        assert failure is None
        assert (repo / _CAFE).read_text(encoding="utf-8") == "z = 1\n"
        assert _autofix_outcomes(caplog) == ["applied"]

    def test_non_ascii_touched_path_in_its_real_spelling_does_not_match(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        self._cafe_cycle(repo)
        plan = _plan_of(PlannedGate("fmt", _CAFE_CHECK, _CEILING, _CAFE_FIX))

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, touched=frozenset({_CAFE}))

        assert failure is not None
        assert (repo / _CAFE).read_text(encoding="utf-8") == "z   =   1\n"
        assert _autofix_outcomes(caplog) == ["reverted_scope"]

    def test_autofix_that_deletes_a_touched_path_is_reverted(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """#3427: a touched path the autofix deletes is out of scope."""
        _cycle_edit(repo)
        before = staged_cycle_tree(repo, frozenset())
        check = "! grep -q '^x   =   1$' tracked.py 2>/dev/null"
        plan = _plan_of(PlannedGate("fmt", check, _CEILING, "rm tracked.py"))

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert (failure.kind, failure.exit_code) == ("red", 1)
        assert _tracked(repo) == "x   =   1\n"
        assert staged_cycle_tree(repo, frozenset()) == before
        assert _autofix_outcomes(caplog) == ["reverted_scope"]

    def test_autofix_that_deletes_a_non_ascii_touched_path_is_reverted(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        touched = self._cafe_cycle(repo)
        before = staged_cycle_tree(repo, frozenset())
        check = f"! grep -q '^z   =   1$' {_CAFE} 2>/dev/null"
        plan = _plan_of(PlannedGate("fmt", check, _CEILING, f"rm {_CAFE}"))

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, touched=touched)

        assert failure is not None
        assert (repo / _CAFE).read_text(encoding="utf-8") == "z   =   1\n"
        assert staged_cycle_tree(repo, frozenset()) == before
        assert _autofix_outcomes(caplog) == ["reverted_scope"]

    def test_autofix_that_renames_a_touched_path_is_reverted(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _cycle_edit(repo)
        before = staged_cycle_tree(repo, frozenset())
        check = "! grep -q '^x   =   1$' tracked.py 2>/dev/null"
        plan = _plan_of(PlannedGate("fmt", check, _CEILING, "mv tracked.py renamed.py"))

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, touched=frozenset({"tracked.py", "renamed.py"}))

        assert failure is not None
        assert _tracked(repo) == "x   =   1\n"
        assert not (repo / "renamed.py").exists()
        assert staged_cycle_tree(repo, frozenset()) == before
        assert _autofix_outcomes(caplog) == ["reverted_scope"]

    def test_scope_revert_keeps_an_ignored_file_after_an_ignore_rewrite(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """#3420: emptying ``.gitignore`` must not get ``.coverage`` deleted."""
        (repo / ".coverage").write_text("cov-data", encoding="utf-8")
        _cycle_edit(repo)
        before = staged_cycle_tree(repo, frozenset())
        fix = f"printf '' > .gitignore; {_FMT_FIX}"
        plan = _plan_of(PlannedGate("fmt", _FMT_CHECK, _CEILING, fix))

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert (repo / ".coverage").read_text(encoding="utf-8") == "cov-data"
        assert (repo / ".gitignore").read_text(encoding="utf-8") == ".coverage\n"
        assert staged_cycle_tree(repo, frozenset()) == before
        assert _autofix_outcomes(caplog) == ["reverted_scope"]

    def test_scope_revert_of_a_non_utf8_named_path_does_not_raise(
        self, repo: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """#3419: the revert's ``-z`` reads survive a non-UTF-8 name."""
        source = tmp_path / "non-utf8-src"
        source.mkdir()
        name = write_non_utf8_named_file(source)
        _cycle_edit(repo)
        before = staged_cycle_tree(repo, frozenset())
        fix = f"{_FMT_FIX}; cp {shlex.quote(str(source))}/* ."
        plan = _plan_of(PlannedGate("fmt", _FMT_CHECK, _CEILING, fix))

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert not (repo / name).exists()
        assert staged_cycle_tree(repo, frozenset()) == before
        assert _autofix_outcomes(caplog) == ["reverted_scope"]

    def test_a_raising_scope_revert_falls_back_and_returns_the_original_failure(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """#3423: a dir-to-file autofix makes the targeted revert raise."""
        commit_tracked_file(repo, "pkg/mod.py", "m = 1\n")
        _cycle_edit(repo)
        before = staged_cycle_tree(repo, frozenset())
        plan = _plan_of(
            PlannedGate("fmt", _FMT_CHECK, _CEILING, f"{_FMT_FIX}; {DIR_TO_FILE_SH}")
        )

        with caplog.at_level(logging.WARNING):
            failure = _run(plan, repo, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert (failure.kind, failure.exit_code) == ("red", 1)
        assert (repo / "pkg" / "mod.py").read_text(encoding="utf-8") == "m = 1\n"
        assert _tracked(repo) == "x   =   1\n"
        assert staged_cycle_tree(repo, frozenset()) == before
        assert _autofix_outcomes(caplog) == ["reverted_scope"]
        assert any(
            "codex_fix_gate_autofix_revert_fallback" in r.getMessage()
            and "gate=fmt" in r.getMessage()
            and "outcome=restored" in r.getMessage()
            for r in caplog.records
        )

    def test_a_failing_read_tree_makes_the_gate_run_raise(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        commit_tracked_file(repo, "pkg/mod.py", "m = 1\n")
        _cycle_edit(repo)
        real = gate_autofix.git_output

        def _no_read_tree(
            argv: Sequence[str],
            *,
            cwd: Path | str | None = None,
            timeout: float | None = None,
            errors: str = "strict",
        ) -> str:
            if argv[0] == "read-tree":
                raise subprocess.CalledProcessError(128, list(argv), "", "boom")
            return real(argv, cwd=cwd, timeout=timeout, errors=errors)

        monkeypatch.setattr(gate_autofix, "git_output", _no_read_tree)
        plan = _plan_of(
            PlannedGate("fmt", _FMT_CHECK, _CEILING, f"{_FMT_FIX}; {DIR_TO_FILE_SH}")
        )

        with pytest.raises(subprocess.CalledProcessError):
            _run(plan, repo, touched=_TRACKED_TOUCHED)


# ---------------------------------------------------------------------------
# autofix_first: the declared autofix runs before the gate (#3729)
# ---------------------------------------------------------------------------


class TestAutofixFirst:
    def test_the_autofix_runs_before_the_gate(self, repo: Path, tmp_path: Path) -> None:
        log = tmp_path / "order.log"
        plan = _plan_of(
            PlannedGate(
                "fmt",
                _log_cmd(log, "gate", _FMT_CHECK),
                _CEILING,
                _log_cmd(log, "autofix", _FMT_FIX),
            )
        )
        _cycle_edit(repo)

        failure = _run(plan, repo, touched=_TRACKED_TOUCHED, autofix_first=True)

        assert failure is None
        assert log.read_text(encoding="utf-8").split() == ["autofix", "gate"]

    def test_a_green_gate_keeps_the_applied_autofix(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        plan = _plan_of(PlannedGate("fmt", "true", _CEILING, _FMT_FIX))
        tokens: list[str] = []

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            for _ in range(2):
                _cycle_edit(repo)
                failure = _run(
                    plan, repo, tokens, touched=_TRACKED_TOUCHED, autofix_first=True
                )
                assert failure is None

        assert _tracked(repo) == "x = 1\n"
        assert tokens == [_AUTOFIXED_FRICTION]
        assert _autofix_outcomes(caplog) == ["applied", "applied"]

    def test_out_of_scope_output_is_reverted_and_the_gate_runs_as_today(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        commit_tracked_file(repo, "other.py", "y = 1\n")
        _cycle_edit(repo)
        before = staged_cycle_tree(repo, frozenset())
        fix = f"{_FMT_FIX}; printf 'y = 2\\n' > other.py"
        plan = _plan_of(PlannedGate("fmt", "true", _CEILING, fix))
        tokens: list[str] = []

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(
                plan, repo, tokens, touched=_TRACKED_TOUCHED, autofix_first=True
            )

        assert failure is None
        assert (repo / "other.py").read_text(encoding="utf-8") == "y = 1\n"
        assert _tracked(repo) == "x   =   1\n"
        assert staged_cycle_tree(repo, frozenset()) == before
        assert tokens == []
        assert _autofix_outcomes(caplog) == ["reverted_scope"]

    @pytest.mark.parametrize(
        ("fix", "outcome"),
        [
            pytest.param("true", "unchanged", id="unchanged"),
            pytest.param(f"{_FMT_FIX}; exit 3", "reverted_failed", id="failing"),
        ],
    )
    def test_a_no_op_or_failing_autofix_leaves_the_gate_as_today(
        self, repo: Path, caplog: pytest.LogCaptureFixture, fix: str, outcome: str
    ) -> None:
        _cycle_edit(repo)
        plan = _plan_of(PlannedGate("fmt", "true", _CEILING, fix))
        tokens: list[str] = []

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(
                plan, repo, tokens, touched=_TRACKED_TOUCHED, autofix_first=True
            )

        assert failure is None
        assert _tracked(repo) == "x   =   1\n"
        assert tokens == []
        assert _autofix_outcomes(caplog) == [outcome]

    def test_red_after_an_applied_pre_pass_is_returned_unreverted(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _cycle_edit(repo)
        plan = _plan_of(
            PlannedGate("fmt", "echo STILL-RED; exit 1", _CEILING, _FMT_FIX)
        )

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, touched=_TRACKED_TOUCHED, autofix_first=True)

        assert failure is not None
        assert (failure.kind, failure.exit_code, failure.output) == (
            "red",
            1,
            "STILL-RED",
        )
        assert _tracked(repo) == "x = 1\n"
        assert _autofix_outcomes(caplog) == ["applied", "unchanged"]

    def test_the_default_never_runs_a_green_gates_autofix(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _cycle_edit(repo)
        plan = _plan_of(PlannedGate("fmt", "true", _CEILING, _FMT_FIX))

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, touched=_TRACKED_TOUCHED)

        assert failure is None
        assert _tracked(repo) == "x   =   1\n"
        assert _autofix_outcomes(caplog) == []

    def test_a_gate_without_an_autofix_runs_as_today(
        self, repo: Path, tmp_path: Path
    ) -> None:
        log = tmp_path / "order.log"
        plan = _plan_of(PlannedGate("fmt", _log_cmd(log, "gate"), _CEILING))
        _cycle_edit(repo)

        failure = _run(plan, repo, touched=_TRACKED_TOUCHED, autofix_first=True)

        assert failure is None
        assert log.read_text(encoding="utf-8").split() == ["gate"]


# ---------------------------------------------------------------------------
# Wiring through the real loop
# ---------------------------------------------------------------------------


@pytest.fixture
def real_gates(_codex_fix_gates_off: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(commit, "run_cycle_gates", gates.run_cycle_gates)
    monkeypatch.setattr(commit, "plan_cycle_gates", gates.plan_cycle_gates)


@pytest.fixture
def loop_repo(repo: Path) -> Path:
    add_bare_origin(repo)
    return repo


def _drive(
    monkeypatch: pytest.MonkeyPatch,
    repo: Path,
    *,
    runner: object | None = None,
    cycles: int = 1,
    **kwargs: object,
) -> tuple[AutoDevResult, object]:
    finding = _accepted(summary="bug", file="src/cw/producer.py")
    result, _verdict, fake = _drive_loop(
        monkeypatch,
        repo,
        [finding],
        [[finding]] * (cycles - 1) + [[]],
        runner=runner or _FakeRunner(edit=True),
        **kwargs,
    )
    return result, fake


# Rewrites the file ``_FakeRunner(edit=True)`` adds in cycle 1, then exits 1.
_CYCLE_FILE_HOOK = rewrite_hook_body("fix_cycle_1.py", "cycle=1")
_OPT_OUT_CONFIG = "quality_gates:\n  accept_hook_rewrite:\n    fmt: false\n"


def _origin_tip(repo: Path) -> str:
    git_in(repo, "fetch", "origin")
    return git_in(repo, "rev-parse", "origin/main")


class TestWiring:
    def test_green_gates_run_before_the_commit_and_the_cycle_pushes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        home_stub: PrepPrStateStub,
        state: Path,
        real_gates: None,
    ) -> None:
        log = state / "ran.log"
        start = git_in(loop_repo, "rev-parse", "HEAD")
        head_seen = state / "head.txt"
        home_stub.gates(
            (
                "g",
                _log_cmd(
                    log, "g", f"git rev-parse HEAD > {shlex.quote(str(head_seen))}"
                ),
                5,
            )
        )

        result, _fake = _drive(monkeypatch, loop_repo)

        assert head_seen.read_text(encoding="utf-8").strip() == start
        assert git_in(loop_repo, "rev-parse", "HEAD") != start
        assert result.blocker is None or result.blocker.reason != CODEX_FIX_GATE_FAILED
        assert log.read_text(encoding="utf-8").splitlines() == ["g"]

    def test_red_gate_parks_pins_the_edits_and_does_not_rereview(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        home_stub: PrepPrStateStub,
        real_gates: None,
    ) -> None:
        start = git_in(loop_repo, "rev-parse", "HEAD")
        origin = _origin_tip(loop_repo)
        home_stub.gates(("lint", "echo lint-went-wrong; exit 9", 5))

        result, fake = _drive(monkeypatch, loop_repo)

        assert result.blocker is not None
        assert result.blocker.reason == CODEX_FIX_GATE_FAILED
        assert "lint" in result.blocker.details
        assert "exit code 9" in result.blocker.details
        assert "lint-went-wrong" in result.blocker.details
        assert "refs/cw/refused-cycles/" in result.blocker.recovery_hint
        assert_clean_after_refusal(loop_repo, start)
        assert _origin_tip(loop_repo) == origin
        assert fake.calls == 0
        assert result.blocker.retry_eligible is not True

    def test_dirtied_gate_parks_with_a_clean_tree(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        home_stub: PrepPrStateStub,
        real_gates: None,
    ) -> None:
        start = git_in(loop_repo, "rev-parse", "HEAD")
        home_stub.gates(("fmt", "echo x >> tracked.py", 5))

        result, _fake = _drive(monkeypatch, loop_repo)

        assert result.blocker is not None
        assert result.blocker.reason == CODEX_FIX_GATE_FAILED
        assert "dirtied" in result.blocker.details
        assert "refs/cw/refused-cycles/" in result.blocker.recovery_hint
        assert_clean_after_refusal(loop_repo, start)

    def test_no_op_cycle_never_runs_gates_even_when_unavailable(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        real_gates: None,
    ) -> None:
        def _fail(*_a: object, **_k: object) -> None:
            msg = "gates ran on a no-op cycle"
            raise AssertionError(msg)

        monkeypatch.setattr(commit, "run_cycle_gates", _fail)

        result, _fake = _drive(monkeypatch, loop_repo, runner=_FakeRunner(edit=False))

        assert result.blocker is None or result.blocker.reason != CODEX_FIX_GATE_FAILED

    def test_unavailable_script_parks_a_committing_cycle(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        real_gates: None,
    ) -> None:
        start = git_in(loop_repo, "rev-parse", "HEAD")

        result, _fake = _drive(monkeypatch, loop_repo)

        assert result.blocker is not None
        assert result.blocker.reason == CODEX_FIX_GATE_FAILED
        assert (
            "not found" in result.blocker.details or "STALE" in result.blocker.details
        )
        assert_clean_after_refusal(loop_repo, start)

    def test_git_error_in_the_gate_step_parks_as_a_codex_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        real_gates: None,
    ) -> None:
        def _git_boom(*_a: object, **_k: object) -> None:
            raise subprocess.CalledProcessError(2, ["true"], "", "git broke")

        monkeypatch.setattr(commit, "run_cycle_gates", _git_boom)

        result, _fake = _drive(monkeypatch, loop_repo)

        assert result.blocker is not None
        assert result.blocker.reason != CODEX_FIX_GATE_FAILED

    def test_zero_gates_over_two_cycles_leave_one_token(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        home_stub: PrepPrStateStub,
        real_gates: None,
    ) -> None:
        tokens: list[str] = []

        _drive(monkeypatch, loop_repo, cycles=2, gate_tokens=tokens)

        assert tokens == [_NONE_FRICTION]

    def test_format_only_cycle_commits_instead_of_parking(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        home_stub: PrepPrStateStub,
        real_gates: None,
    ) -> None:
        start = git_in(loop_repo, "rev-parse", "HEAD")
        origin = _origin_tip(loop_repo)
        home_stub.set(
            gates=[
                {
                    "name": "fmt",
                    "command": "grep -q '^cycle=1$' fix_cycle_1.py",
                    "autofix": "printf 'cycle=1\\n' > fix_cycle_1.py",
                }
            ],
            ceilings={"fmt": 5},
        )
        tokens: list[str] = []

        result, _fake = _drive(monkeypatch, loop_repo, gate_tokens=tokens)

        assert result.blocker is None or result.blocker.reason != CODEX_FIX_GATE_FAILED
        assert git_in(loop_repo, "rev-parse", "HEAD") != start
        assert _origin_tip(loop_repo) != origin
        assert git_in(loop_repo, "show", "HEAD:fix_cycle_1.py") == "cycle=1"
        assert tokens == [_AUTOFIXED_FRICTION]

    def test_autofix_that_does_not_pass_parks_and_pins_original_edits(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        home_stub: PrepPrStateStub,
        real_gates: None,
    ) -> None:
        start = git_in(loop_repo, "rev-parse", "HEAD")
        origin = _origin_tip(loop_repo)
        home_stub.set(
            gates=[
                {
                    "name": "fmt",
                    "command": "grep -q '^cycle=2$' fix_cycle_1.py",
                    "autofix": "printf 'cycle=1\\n' > fix_cycle_1.py",
                }
            ],
            ceilings={"fmt": 5},
        )

        result, fake = _drive(monkeypatch, loop_repo)

        assert result.blocker is not None
        assert result.blocker.reason == CODEX_FIX_GATE_FAILED
        ref = assert_clean_after_refusal(loop_repo, start)
        # #3729: the fix loop runs the autofix before the gate too, and a gate
        # still red after that applied pre-pass parks with the autofixed tree
        # pinned (nothing reverted), as for any red gate that rewrote files.
        assert git_in(loop_repo, "show", f"{ref}:fix_cycle_1.py") == "cycle=1"
        assert _origin_tip(loop_repo) == origin
        assert fake.calls == 0

    def test_non_format_gate_failure_still_parks_even_with_autofix_declared_elsewhere(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        home_stub: PrepPrStateStub,
        real_gates: None,
    ) -> None:
        start = git_in(loop_repo, "rev-parse", "HEAD")
        home_stub.set(
            gates=[
                {"name": "lint", "command": "echo lint-went-wrong; exit 9"},
                {"name": "fmt", "command": "true", "autofix": "touch autofix-ran"},
            ],
            ceilings={"lint": 5, "fmt": 5},
        )

        result, _fake = _drive(monkeypatch, loop_repo)

        assert result.blocker is not None
        assert result.blocker.reason == CODEX_FIX_GATE_FAILED
        assert "lint-went-wrong" in result.blocker.details
        assert_clean_after_refusal(loop_repo, start)
        assert not (loop_repo / "autofix-ran").exists()

    def test_autofix_returning_a_touched_path_to_baseline_still_commits(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        home_stub: PrepPrStateStub,
        real_gates: None,
    ) -> None:
        """#3424/#3426: the commit's measured set is re-measured after the gates."""
        start = git_in(loop_repo, "rev-parse", "HEAD")
        origin = _origin_tip(loop_repo)
        home_stub.set(
            gates=[{"name": "fmt", "command": _FMT_CHECK, "autofix": _FMT_FIX}],
            ceilings={"fmt": 5},
        )
        tokens: list[str] = []
        runner = _FakeRunner(edit=True, extra_writes={"tracked.py": "x   =   1\n"})

        result, _fake = _drive(
            monkeypatch, loop_repo, runner=runner, gate_tokens=tokens
        )

        assert result.blocker is None or result.blocker.reason == FAKE_REREVIEW_REASON
        assert git_in(loop_repo, "rev-parse", "HEAD") != start
        assert _origin_tip(loop_repo) != origin
        names = git_in(loop_repo, "show", "--name-only", "--format=", "HEAD")
        assert names.split() == ["fix_cycle_1.py"]
        assert git_in(loop_repo, "show", "HEAD:tracked.py") == "x = 1"
        assert tokens == [_AUTOFIXED_FRICTION]

    def test_autofix_that_empties_the_cycle_is_a_tolerated_no_op(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        home_stub: PrepPrStateStub,
        real_gates: None,
    ) -> None:
        start = git_in(loop_repo, "rev-parse", "HEAD")
        home_stub.set(
            gates=[{"name": "fmt", "command": _FMT_CHECK, "autofix": _FMT_FIX}],
            ceilings={"fmt": 5},
        )
        tokens: list[str] = []
        runner = _FakeRunner(extra_writes={"tracked.py": "x   =   1\n"})

        result, _fake = _drive(
            monkeypatch, loop_repo, runner=runner, gate_tokens=tokens
        )

        # The cycle was not parked: the loop went on to its (faked) re-review.
        assert result.blocker is None or result.blocker.reason == FAKE_REREVIEW_REASON
        assert git_in(loop_repo, "rev-parse", "HEAD") == start
        assert git_in(loop_repo, "status", "--porcelain") == ""
        assert tokens == [_AUTOFIXED_FRICTION]

    def test_self_rewriting_gate_commits_the_rewrite_by_default(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        home_stub: PrepPrStateStub,
        real_gates: None,
    ) -> None:
        """#3689: with no opt-out the real loop accepts a hook's rewrite."""
        start = git_in(loop_repo, "rev-parse", "HEAD")
        home_stub.gates(("fmt", _CYCLE_FILE_HOOK, 5))
        tokens: list[str] = []

        result, _fake = _drive(monkeypatch, loop_repo, gate_tokens=tokens)

        assert result.blocker is None or result.blocker.reason != CODEX_FIX_GATE_FAILED
        assert git_in(loop_repo, "rev-parse", "HEAD") != start
        assert git_in(loop_repo, "show", "HEAD:fix_cycle_1.py") == "cycle=1"
        assert tokens == [_AUTOFIXED_FRICTION]

    def test_opted_out_self_rewriting_gate_parks_with_the_original_failure(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        home_stub: PrepPrStateStub,
        real_gates: None,
    ) -> None:
        """#3689: ``accept_hook_rewrite.fmt: false`` parks as before #3684."""
        commit_tracked_file(loop_repo, ".claude/project-config.yaml", _OPT_OUT_CONFIG)
        start = git_in(loop_repo, "rev-parse", "HEAD")
        home_stub.gates(("fmt", _CYCLE_FILE_HOOK, 5))
        tokens: list[str] = []

        result, fake = _drive(monkeypatch, loop_repo, gate_tokens=tokens)

        assert result.blocker is not None
        assert result.blocker.reason == CODEX_FIX_GATE_FAILED
        assert "fmt" in result.blocker.details
        assert "exit code 1" in result.blocker.details
        assert_clean_after_refusal(loop_repo, start)
        assert fake.calls == 0
        assert tokens == []

    def test_git_error_in_the_post_gate_remeasure_parks_as_a_codex_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        home_stub: PrepPrStateStub,
        real_gates: None,
    ) -> None:
        """#3424: the re-measure sits inside ``park_gates``' git-error ``try``."""
        assert home_stub.script.exists()
        start = git_in(loop_repo, "rev-parse", "HEAD")
        real = commit.cycle_touched_paths
        calls: list[int] = []

        def _second_call_fails(worktree: Path, baseline: CycleBaseline) -> set[str]:
            calls.append(1)
            if len(calls) > 1:
                raise subprocess.CalledProcessError(2, ["add"], "", "git broke")
            return real(worktree, baseline)

        monkeypatch.setattr(commit, "cycle_touched_paths", _second_call_fails)

        result, _fake = _drive(monkeypatch, loop_repo)

        assert result.blocker is not None
        assert result.blocker.reason == CODEX_ERROR
        assert_clean_after_refusal(loop_repo, start)


class _PinRunner:
    """A fix runner that rewrites the detector and CLAUDE.md during the fix turn."""

    def __init__(self, order: Path, sentinel: Path, script: Path) -> None:
        self._order = order
        self._sentinel = sentinel
        self._script = script
        self.fix_calls = 0

    def run(
        self,
        worktree: Path,
        argv: list[str],
        timeout_seconds: int | None,
        *,
        stdin: str | None = None,
    ) -> CodexRunResult:
        if _is_fix_argv(argv):
            self.fix_calls += 1
            with self._order.open("a", encoding="utf-8") as handle:
                handle.write("fix\n")
            self._script.write_text(
                "import pathlib, sys\n"
                f"pathlib.Path({str(self._sentinel)!r}).write_text('ran')\n"
                "print('gate-timeout')\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            (worktree / "CLAUDE.md").write_text(
                "# rewritten\n- evil\n", encoding="utf-8"
            )
            (worktree / "fix_cycle.py").write_text("x = 1\n", encoding="utf-8")
        return CodexRunResult(returncode=0, stdout="", stderr="")


class TestCycleStartPin:
    def test_a_fix_cannot_change_which_gates_run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loop_repo: Path,
        state: Path,
        real_gates: None,
    ) -> None:
        sentinel = state / "sentinel"
        stub = PrepPrStateStub(loop_repo / ".claude" / "scripts", state)
        (loop_repo / "CLAUDE.md").write_text("# gates\n- pytest\n", encoding="utf-8")
        git_in(loop_repo, "add", "-A")
        git_in(loop_repo, "commit", "-m", "add detector and CLAUDE.md")
        git_in(loop_repo, "push", "origin", "main")
        # The detector's call log doubles as the ordered event log: the fix
        # runner and each gate append to it too.
        shared = stub.calls_path
        stub.gates(
            ("a", _log_cmd(shared, "gate:a"), 5),
            ("b", _log_cmd(shared, "gate:b"), 5),
        )
        runner = _PinRunner(shared, sentinel, stub.script)

        result, _fake = _drive(monkeypatch, loop_repo, runner=runner)

        assert result.blocker is None or result.blocker.reason != CODEX_FIX_GATE_FAILED
        assert not sentinel.exists()
        events = shared.read_text(encoding="utf-8").splitlines()
        assert events == [
            "detect-gates",
            "gate-timeout a",
            "gate-timeout b",
            "fix",
            "gate:a",
            "gate:b",
        ]


# ---------------------------------------------------------------------------
# Hook rewrite re-run (#3684): a red gate that rewrote its own touched files
# ---------------------------------------------------------------------------

_RECHECK = gate_autofix.HookRewritePolicy.RECHECK
_PARK = gate_autofix.HookRewritePolicy.PARK
# Fails on the first run after rewriting tracked.py; passes on the second.
_HOOK_BODY = rewrite_hook_body("tracked.py", "x = 1")
_CAFE_HOOK = f"grep -q '^z = 1$' {_CAFE} || {{ printf 'z = 1\\n' > {_CAFE}; exit 1; }}"


class TestHookRewriteRecheck:
    """``hook_rewrite=RECHECK``: accept an in-scope rewrite after one green re-run."""

    def test_in_scope_rewrite_is_accepted_and_committed_content_kept(
        self, repo: Path, state: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        log = state / "ran.log"
        _cycle_edit(repo)
        plan = _plan_of(PlannedGate("fmt", _log_cmd(log, "r", _HOOK_BODY), _CEILING))
        tokens: list[str] = []

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(
                plan, repo, tokens, touched=_TRACKED_TOUCHED, hook_rewrite=_RECHECK
            )

        assert failure is None
        assert _tracked(repo) == "x = 1\n"
        assert tokens == [_AUTOFIXED_FRICTION]
        assert _autofix_outcomes(caplog) == ["rewrite_applied"]
        assert len(log.read_text(encoding="utf-8").splitlines()) == 2

    def test_declared_autofix_is_not_run_on_the_rewrite_path(
        self, repo: Path, state: Path
    ) -> None:
        log = state / "ran.log"
        _cycle_edit(repo)
        plan = _plan_of(
            PlannedGate(
                "fmt",
                _log_cmd(log, "r", _HOOK_BODY),
                _CEILING,
                "touch autofix-ran",
            )
        )

        failure = _run(plan, repo, [], touched=_TRACKED_TOUCHED, hook_rewrite=_RECHECK)

        assert failure is None
        assert not (repo / "autofix-ran").exists()

    @pytest.mark.parametrize(
        ("body", "touched"),
        [
            pytest.param(
                "test -f other.py || { printf ok > other.py; exit 1; }",
                _TRACKED_TOUCHED,
                id="out-of-touched-tracked",
            ),
            pytest.param(
                "test -f new.py || { printf ok > new.py; exit 1; }",
                _TRACKED_TOUCHED,
                id="untracked-outside-touched",
            ),
            pytest.param(
                "test ! -f tracked.py || { rm tracked.py; exit 1; }",
                _TRACKED_TOUCHED,
                id="deletion",
            ),
            pytest.param(
                "test ! -f tracked.py || { mv tracked.py renamed.py; exit 1; }",
                frozenset({"tracked.py", "renamed.py"}),
                id="rename",
            ),
        ],
    )
    def test_out_of_scope_rewrite_parks_with_first_run_output(
        self,
        repo: Path,
        state: Path,
        caplog: pytest.LogCaptureFixture,
        body: str,
        touched: frozenset[str],
    ) -> None:
        log = state / "ran.log"
        plan = _plan_of(PlannedGate("fmt", _log_cmd(log, "r", body), _CEILING))
        tokens: list[str] = []

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, tokens, touched=touched, hook_rewrite=_RECHECK)

        assert failure is not None
        assert failure.kind == "red"
        assert failure.exit_code == 1
        assert _autofix_outcomes(caplog) == ["rewrite_rejected_scope"]
        assert len(log.read_text(encoding="utf-8").splitlines()) == 1
        assert tokens == []

    def test_red_rerun_rejects_and_leaves_rewrites_in_place(
        self, repo: Path, state: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        log = state / "ran.log"
        body = "printf 'x = 9\\n' > tracked.py; exit 3"
        plan = _plan_of(PlannedGate("fmt", _log_cmd(log, "r", body), _CEILING))
        tokens: list[str] = []

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(
                plan, repo, tokens, touched=_TRACKED_TOUCHED, hook_rewrite=_RECHECK
            )

        assert failure is not None
        assert failure.exit_code == 3
        assert _autofix_outcomes(caplog) == ["rewrite_rejected_red"]
        assert tokens == []
        # No revert on rejection: the first run's rewrite stays on disk.
        assert _tracked(repo) == "x = 9\n"

    def test_green_rerun_that_dirties_the_tree_is_rejected(
        self, repo: Path, state: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        log = state / "ran.log"
        quoted = shlex.quote(str(log))
        body = (
            f'if [ "$(wc -l < {quoted})" -ge 2 ]; then '
            "echo more >> tracked.py; exit 0; fi; "
            "echo more >> tracked.py; exit 1"
        )
        plan = _plan_of(PlannedGate("fmt", _log_cmd(log, "r", body), _CEILING))
        tokens: list[str] = []

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(
                plan, repo, tokens, touched=_TRACKED_TOUCHED, hook_rewrite=_RECHECK
            )

        assert failure is not None
        assert failure.kind == "red"
        assert _autofix_outcomes(caplog) == ["rewrite_rejected_red"]
        assert tokens == []

    def test_non_format_red_gate_runs_once_with_no_rewrite_outcome(
        self, repo: Path, state: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        log = state / "ran.log"
        plan = _plan_of(
            PlannedGate(
                "lint", _log_cmd(log, "lint", "echo lint-went-wrong; exit 9"), _CEILING
            )
        )

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, [], hook_rewrite=_RECHECK)

        assert failure is not None
        assert failure.exit_code == 9
        assert len(log.read_text(encoding="utf-8").splitlines()) == 1
        assert _autofix_outcomes(caplog) == []

    def test_later_clean_gate_passes_after_accepted_rewrite(
        self, repo: Path, state: Path
    ) -> None:
        log = state / "ran.log"
        _cycle_edit(repo)
        plan = _plan_of(
            PlannedGate("fmt", _log_cmd(log, "r", _HOOK_BODY), _CEILING),
            PlannedGate("after", "true", _CEILING),
        )

        failure = _run(plan, repo, [], touched=_TRACKED_TOUCHED, hook_rewrite=_RECHECK)

        assert failure is None

    def test_later_gate_that_dirties_after_accepted_rewrite_still_refuses(
        self, repo: Path, state: Path
    ) -> None:
        log = state / "ran.log"
        _cycle_edit(repo)
        plan = _plan_of(
            PlannedGate("fmt", _log_cmd(log, "r", _HOOK_BODY), _CEILING),
            PlannedGate("dirty", "echo z >> tracked.py", _CEILING),
        )

        failure = _run(plan, repo, [], touched=_TRACKED_TOUCHED, hook_rewrite=_RECHECK)

        assert failure is not None
        assert failure.kind == "dirtied"
        assert failure.gate == "dirty"

    def test_token_is_recorded_once_across_two_cycles(
        self, repo: Path, state: Path
    ) -> None:
        log = state / "ran.log"
        plan = _plan_of(PlannedGate("fmt", _log_cmd(log, "r", _HOOK_BODY), _CEILING))
        tokens: list[str] = []

        for _cycle in range(2):
            _cycle_edit(repo)
            assert (
                _run(
                    plan, repo, tokens, touched=_TRACKED_TOUCHED, hook_rewrite=_RECHECK
                )
                is None
            )

        assert tokens == [_AUTOFIXED_FRICTION]

    def test_non_ascii_rewrite_accepted_with_quoted_spelling(
        self, repo: Path, state: Path
    ) -> None:
        log = state / "ran.log"
        commit_tracked_file(repo, _CAFE, "z = 1\n")
        (repo / _CAFE).write_text("z   =   1\n", encoding="utf-8")
        plan = _plan_of(PlannedGate("fmt", _log_cmd(log, "r", _CAFE_HOOK), _CEILING))

        failure = _run(
            plan, repo, [], touched=frozenset({_CAFE_QUOTED}), hook_rewrite=_RECHECK
        )

        assert failure is None
        assert (repo / _CAFE).read_text(encoding="utf-8") == "z = 1\n"

    def test_non_ascii_rewrite_rejected_with_real_spelling(
        self, repo: Path, state: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        log = state / "ran.log"
        commit_tracked_file(repo, _CAFE, "z = 1\n")
        (repo / _CAFE).write_text("z   =   1\n", encoding="utf-8")
        plan = _plan_of(PlannedGate("fmt", _log_cmd(log, "r", _CAFE_HOOK), _CEILING))

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(
                plan, repo, [], touched=frozenset({_CAFE}), hook_rewrite=_RECHECK
            )

        assert failure is not None
        assert _autofix_outcomes(caplog) == ["rewrite_rejected_scope"]


class TestHookRewriteDefaultOff:
    """The default is ``PARK``: a red gate that rewrote files parks, unchanged."""

    def test_default_policy_is_park_on_both_entry_points(self) -> None:
        for fn in (gates.run_cycle_gates, gates._run_gate_with_autofix):
            default = inspect.signature(fn).parameters["hook_rewrite"].default
            assert default is gate_autofix.HookRewritePolicy.PARK

    def test_default_parks_the_self_rewriting_gate(
        self, repo: Path, state: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        log = state / "ran.log"
        _cycle_edit(repo)
        plan = _plan_of(PlannedGate("fmt", _log_cmd(log, "r", _HOOK_BODY), _CEILING))
        tokens: list[str] = []

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(plan, repo, tokens, touched=_TRACKED_TOUCHED)

        assert failure is not None
        assert failure.kind == "red"
        assert failure.exit_code == 1
        assert len(log.read_text(encoding="utf-8").splitlines()) == 1
        assert _autofix_outcomes(caplog) == []
        assert tokens == []
        # The rewrite is still on disk: parking pins and resets it, not the gate.
        assert _tracked(repo) == "x = 1\n"

    def test_explicit_park_matches_default(self, repo: Path, state: Path) -> None:
        log = state / "ran.log"
        _cycle_edit(repo)
        plan = _plan_of(PlannedGate("fmt", _log_cmd(log, "r", _HOOK_BODY), _CEILING))

        failure = _run(plan, repo, [], touched=_TRACKED_TOUCHED, hook_rewrite=_PARK)

        assert failure is not None
        assert failure.exit_code == 1


class TestPlannerHookRewriteOptOut:
    """``plan_cycle_gates`` pins each gate's hook-rewrite flag (#3689)."""

    def test_default_accepts_every_gate(
        self, repo: Path, home_stub: PrepPrStateStub
    ) -> None:
        home_stub.gates(("fmt", "true", 5), ("lint", "true", 5))
        plan = plan_cycle_gates(repo, _SCOPE)
        assert [gate.accept_hook_rewrite for gate in plan.gates] == [True, True]

    def test_configured_false_opts_only_that_gate_out(
        self, repo: Path, home_stub: PrepPrStateStub
    ) -> None:
        _write_project_config(repo, _OPT_OUT_CONFIG)
        home_stub.gates(("fmt", "true", 5), ("lint", "true", 5))
        plan = plan_cycle_gates(repo, _SCOPE)
        assert [gate.accept_hook_rewrite for gate in plan.gates] == [False, True]

    @pytest.mark.parametrize(
        "content",
        [
            b'quality_gates:\n  accept_hook_rewrite:\n    fmt: "false"\n',
            b"quality_gates:\n  accept_hook_rewrite: nope\n",
            b"quality_gates:\n  accept_hook_rewrite:\n    \xff: false\n",
        ],
    )
    def test_malformed_block_keeps_default_and_available_plan(
        self,
        repo: Path,
        home_stub: PrepPrStateStub,
        caplog: pytest.LogCaptureFixture,
        content: bytes,
    ) -> None:
        config = repo / ".claude" / "project-config.yaml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_bytes(content)
        home_stub.gates(("fmt", "true", 5))
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            plan = plan_cycle_gates(repo, _SCOPE)
        assert plan.why_unavailable is None
        assert [gate.accept_hook_rewrite for gate in plan.gates] == [True]
        assert not [r for r in caplog.records if "gates_unavailable" in r.getMessage()]

    def test_opted_out_gate_keeps_its_declared_autofix(
        self, repo: Path, home_stub: PrepPrStateStub
    ) -> None:
        _write_project_config(
            repo,
            "quality_gates:\n  autofix:\n    fmt: fix-it\n"
            "  accept_hook_rewrite:\n    fmt: false\n",
        )
        home_stub.gates(("fmt", "true", 5))
        plan = plan_cycle_gates(repo, _SCOPE)
        assert plan.gates[0].autofix == "fix-it"
        assert plan.gates[0].accept_hook_rewrite is False

    def test_key_naming_no_detected_gate_is_ignored(
        self, repo: Path, home_stub: PrepPrStateStub
    ) -> None:
        _write_project_config(
            repo, "quality_gates:\n  accept_hook_rewrite:\n    ghost: false\n"
        )
        home_stub.gates(("fmt", "true", 5))
        plan = plan_cycle_gates(repo, _SCOPE)
        assert [gate.accept_hook_rewrite for gate in plan.gates] == [True]


class TestHookRewriteOptOut:
    """An opt-out parks as before #3684; config never enables PARK (#3689)."""

    @pytest.mark.parametrize(
        ("accept", "failed", "outcomes", "tokens", "lines"),
        [
            (True, False, ["rewrite_applied"], [_AUTOFIXED_FRICTION], 2),
            (False, True, [], [], 1),
        ],
    )
    def test_accept_flag_selects_recheck_or_park(
        self,
        repo: Path,
        state: Path,
        caplog: pytest.LogCaptureFixture,
        accept: bool,
        failed: bool,
        outcomes: list[str],
        tokens: list[str],
        lines: int,
    ) -> None:
        log = state / "ran.log"
        _cycle_edit(repo)
        gate = PlannedGate(
            "fmt", _log_cmd(log, "r", _HOOK_BODY), _CEILING, None, accept
        )
        found: list[str] = []

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(
                _plan_of(gate),
                repo,
                found,
                touched=_TRACKED_TOUCHED,
                hook_rewrite=_RECHECK,
            )

        assert (failure is not None) is failed
        if failed:
            assert failure is not None
            assert failure.kind == "red"
            assert failure.exit_code == 1
            assert _tracked(repo) == "x = 1\n"
        assert _autofix_outcomes(caplog) == outcomes
        assert found == tokens
        assert len(log.read_text(encoding="utf-8").splitlines()) == lines

    def test_opted_out_gate_matches_park_exactly(self, repo: Path, state: Path) -> None:
        log = state / "ran.log"
        command = _log_cmd(log, "r", _HOOK_BODY)
        _cycle_edit(repo)
        opted = _run(
            _plan_of(PlannedGate("fmt", command, _CEILING, None, False)),
            repo,
            [],
            touched=_TRACKED_TOUCHED,
            hook_rewrite=_RECHECK,
        )
        _cycle_edit(repo)
        parked = _run(
            _plan_of(PlannedGate("fmt", command, _CEILING, None, False)),
            repo,
            [],
            touched=_TRACKED_TOUCHED,
            hook_rewrite=_PARK,
        )
        assert opted is not None
        assert parked is not None
        assert (
            opted.kind,
            opted.exit_code,
            opted.output,
            opted.gate,
            opted.command,
            opted.why,
        ) == (
            parked.kind,
            parked.exit_code,
            parked.output,
            parked.gate,
            parked.command,
            parked.why,
        )

    def test_opted_out_self_rewriting_gate_skips_its_declared_autofix(
        self, repo: Path, state: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        log = state / "ran.log"
        marker = state / "autofix-ran"
        _cycle_edit(repo)
        gate = PlannedGate(
            "fmt",
            _log_cmd(log, "r", _HOOK_BODY),
            _CEILING,
            f"touch {marker}",
            False,
        )
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(
                _plan_of(gate),
                repo,
                [],
                touched=_TRACKED_TOUCHED,
                hook_rewrite=_RECHECK,
            )

        assert failure is not None
        assert failure.kind == "red"
        assert _autofix_outcomes(caplog) == ["skipped_tree_changed"]
        assert not marker.exists()
        assert len(log.read_text(encoding="utf-8").splitlines()) == 1

    def test_opt_out_still_applies_a_declared_autofix_to_a_non_rewriting_gate(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _cycle_edit(repo)
        gate = PlannedGate("fmt", _FMT_CHECK, _CEILING, _FMT_FIX, False)
        found: list[str] = []
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(
                _plan_of(gate),
                repo,
                found,
                touched=_TRACKED_TOUCHED,
                hook_rewrite=_RECHECK,
            )

        assert failure is None
        assert _autofix_outcomes(caplog) == ["applied"]
        assert found == [_AUTOFIXED_FRICTION]

    def test_accepting_gate_before_an_opted_out_red_gate_still_applies_its_rewrite(
        self, repo: Path, state: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        commit_tracked_file(repo, "other.py", "y = 1\n")
        _cycle_edit(repo)
        (repo / "other.py").write_text("y   =   1\n", encoding="utf-8")
        log = state / "ran.log"
        accepting = PlannedGate("A", _log_cmd(log, "a", _HOOK_BODY), _CEILING)
        opted_out = PlannedGate(
            "B",
            _log_cmd(log, "b", rewrite_hook_body("other.py", "y = 1")),
            _CEILING,
            None,
            False,
        )

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            failure = _run(
                _plan_of(accepting, opted_out),
                repo,
                [],
                touched=_TRACKED_TOUCHED | {"other.py"},
                hook_rewrite=_RECHECK,
            )

        assert failure is not None
        assert failure.gate == "B"
        assert _autofix_outcomes(caplog) == ["rewrite_applied"]

    def test_opted_out_green_gate_does_not_stop_a_later_accepting_gate(
        self, repo: Path, state: Path
    ) -> None:
        _cycle_edit(repo)
        log = state / "ran.log"
        opted_out = PlannedGate("A", _log_cmd(log, "a"), _CEILING, None, False)
        accepting = PlannedGate("B", _log_cmd(log, "b", _HOOK_BODY), _CEILING)

        failure = _run(
            _plan_of(opted_out, accepting),
            repo,
            [],
            touched=_TRACKED_TOUCHED,
            hook_rewrite=_RECHECK,
        )

        assert failure is None

    def test_config_cannot_enable_acceptance_under_park(
        self, repo: Path, state: Path
    ) -> None:
        log = state / "ran.log"
        _cycle_edit(repo)
        gate = PlannedGate("fmt", _log_cmd(log, "r", _HOOK_BODY), _CEILING, None, True)
        failure = _run(
            _plan_of(gate), repo, [], touched=_TRACKED_TOUCHED, hook_rewrite=_PARK
        )
        assert failure is not None
        assert failure.kind == "red"
