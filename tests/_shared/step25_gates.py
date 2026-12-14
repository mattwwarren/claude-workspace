"""Step 2.5 gate-key helpers (#2436): the gate_key.py loader and installer,
the claimant doubles, the gate fence locators, and the ``clean_gate_env``
and ``sleeper`` fixtures. A registered plugin. Moved from
``tests/conftest.py`` (#2668).
"""

from __future__ import annotations

import functools
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from tests._shared.git_repos import _clean_git_env
from tests._shared.guard_fences import (
    load_guard_script_module,
    substitute_fence_placeholders,
)
from tests._shared.workflow_text import _REPO_ROOT, _bash_fences, _cmd

if TYPE_CHECKING:
    import types
    from collections.abc import Callable, Iterator, Mapping


# --- Step 2.5 gate key (#2436) ----------------------------------------------
# Shared by tests/test_gate_key.py, tests/test_gate_key_fences.py and the gate-2
# runner in tests/test_scope_conformance_gate_docs.py, so the fence locators,
# the key helper and the claim doubles are spelled once.

GATE_KEY_SCRIPT = _REPO_ROOT / ".claude" / "scripts" / "gate_key.py"


# The pid-namespace link text a fake /proc tree and a built claimant share by
# default (the value observed on the Linux dispatch host).
GATE_KEY_TEST_PIDNS = "pid:[4026531836]"


# The per-claim generation a built claimant carries by default (#2676).
GATE_KEY_TEST_GENERATION = "a1b2c3d4e5f60718"


# Step 2.5 gate 2's numbered bullet and gate 3's, which bound gate 2's section.
_GATE2_START = "2. **File set is within the plan's enumeration**"


_GATE2_END = "3. **Test command exit code is 0:**"


# The line a gate fence prints when gate_key.py resolves nowhere (R15): the one
# place the regex is spelled, so text, executed and gate-2 checks cannot drift.
_GATE_KEY_HELPER_MISSING = re.compile(
    r'GATE_KEY_HELPER_MISSING:[^"\n]*run scripts/install-skills\.sh'
)


@functools.cache
def _gate_key_module() -> types.ModuleType:
    """The stdlib-only gate_key.py, loaded lazily so conftest imports without it."""
    return load_guard_script_module(GATE_KEY_SCRIPT, "gate_key")


def gate_key_for(repo: Path, branch: str) -> str:
    """The gate key the fences derive for *branch* in *repo*'s clone.

    Uses the script's own ``compute_key`` so every fence test shares one
    formula; ``tests/test_gate_key.py`` pins that formula independently.
    """
    key: str = _gate_key_module().compute_key(str((repo / ".git").resolve()), branch)
    return key


def link_real_python3(bin_dir: Path) -> Path:
    """Put ``python3 -> sys.executable`` in *bin_dir*; return *bin_dir*.

    Executed fences call ``python3``; linking the test interpreter keeps them
    off a host ``/usr/bin/python3`` the venv never vetted.
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    link = bin_dir / "python3"
    link.unlink(missing_ok=True)
    link.symlink_to(sys.executable)
    return bin_dir


def install_gate_key(home: Path) -> Path:
    """Copy the real gate_key.py to ``<home>/.claude/scripts``; return the copy."""
    scripts = home / ".claude" / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    target = scripts / GATE_KEY_SCRIPT.name
    target.write_text(GATE_KEY_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    return target


GATE_SLOT_SCRIPT = _REPO_ROOT / ".claude" / "scripts" / "gate_slot.py"


def install_gate_slot(home: Path, body: str | None = None) -> Path:
    """Install gate_slot.py (and its sibling gate_key.py) under *home*.

    Copies the real scripts to ``<home>/.claude/scripts``, or writes *body* as
    ``gate_slot.py`` (a stub slot). Returns the installed ``gate_slot.py``.
    """
    scripts = home / ".claude" / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    target = scripts / GATE_SLOT_SCRIPT.name
    if body is None:
        install_gate_key(home)
        body = GATE_SLOT_SCRIPT.read_text(encoding="utf-8")
    target.write_text(body, encoding="utf-8")
    return target


@pytest.fixture
def clean_gate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear the ambient gate variables a dispatched worker exports (R12).

    A worker shell carries ``CLAUDE_PID``; CI does not. Clearing it (and the
    override and gate root) gives every gate-key test the same environment.
    """
    for name in ("CLAUDE_PID", "CW_GATE_OWNER_PID", "CW_GATE_ROOT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def sleeper() -> Iterator[Callable[[], subprocess.Popen[bytes]]]:
    """Factory for live, killable child processes; teardown reaps every one."""
    children: list[subprocess.Popen[bytes]] = []

    def _start() -> subprocess.Popen[bytes]:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        children.append(child)
        return child

    yield _start
    for child in children:
        if child.poll() is None:
            child.terminate()
        child.wait(timeout=10)


def make_claimant(
    gate_key_module: types.ModuleType,
    worker: int | tuple[int, str],
    shell: int | tuple[int, str],
    *,
    source: str = "CLAUDE_PID",
    note: str = "",
    pidns: str | None = GATE_KEY_TEST_PIDNS,
    generation: str = GATE_KEY_TEST_GENERATION,
) -> Any:
    """Build *gate_key_module*'s ``Claimant`` from two process specs.

    Each spec is a ``(pid, token)`` pair, or a bare pid whose real start token
    is read through the module's default ``Probe`` (so a ``sleeper`` pid can be
    passed directly).
    """

    def _proc(spec: int | tuple[int, str]) -> Any:
        if isinstance(spec, int):
            token = gate_key_module.process_start_token(spec, gate_key_module.Probe())
            assert token is not None, f"no start token for live pid {spec}"
            return gate_key_module.Proc(spec, token)
        return gate_key_module.Proc(spec[0], spec[1])

    return gate_key_module.Claimant(
        _proc(worker), _proc(shell), source, note, pidns, generation
    )


def assert_gate_key_helper_missing(text: str) -> None:
    """Assert *text* carries the missing-helper line ending in the remedy."""
    assert _GATE_KEY_HELPER_MISSING.search(text), text


def _single_bash_fence(text: str, where: str) -> str:
    fences = _bash_fences(text)
    assert len(fences) == 1, f"{where}: expected one bash fence, got {len(fences)}"
    return fences[0]


def _fence_containing(doc: str, marker: str) -> str:
    fences = [fence for fence in _bash_fences(_cmd(doc)) if marker in fence]
    assert len(fences) == 1, f"{doc}: expected one fence with {marker!r}"
    return fences[0]


def gate2_section() -> str:
    """Step 2.5 gate 2, from its numbered bullet to gate 3's (#2141)."""
    content = _cmd("auto-dev-impl.md")
    start = content.index(_GATE2_START)
    end = content.index(_GATE2_END, start)
    return content[start:end]


def gate2_fence() -> str:
    """The body of Step 2.5 gate 2's job in ``auto-dev-impl.md`` (#4268)."""
    return gate_job_body(gate2_launch_fence(), end="CW_STEP25_GATE2")


def gate2_launch_fence() -> str:
    """Gate 2's whole bash fence: the heredoc and the job launch."""
    return _single_bash_fence(gate2_section(), "gate 2")


# The heredoc that holds a Step 2.5 gate job body (#4268): the line that opens
# it, and its column-0 terminator.
_JOB_BODY_OPEN = "<<'CW_STEP25' || :"
_JOB_BODY_END = "CW_STEP25"


def gate_job_body(fence: str, *, end: str = _JOB_BODY_END) -> str:
    """The job body a Step 2.5 launch fence holds: the text between its
    ``<<'CW_STEP25' || :`` line and the column-0 ``CW_STEP25`` terminator."""
    lines = fence.splitlines()
    opening = f"<<'{end}' || :"
    start = next(i for i, line in enumerate(lines) if line.endswith(opening))
    stop = lines.index(end, start + 1)
    return "\n".join(lines[start + 1 : stop]) + "\n"


def impl_gate_job_fence() -> str:
    """Step 2.5 gate 3's launch fence in ``auto-dev-impl.md`` (#4268)."""
    return _fence_containing("auto-dev-impl.md", _JOB_BODY_OPEN)


def impl_gate_job_body() -> str:
    """The body of the one Step 2.5 gate job in ``auto-dev-impl.md`` (#4268):
    it claims the gate path, owns the temp worktree and runs gates 1, 3-5."""
    return gate_job_body(impl_gate_job_fence())


def monolith_launch_fence() -> str:
    """``auto-dev.md``'s whole Mitigation 1 fence: the heredoc and the launch."""
    return _fence_containing("auto-dev.md", _JOB_BODY_OPEN)


def monolith_gate_fence() -> str:
    """The body of ``auto-dev.md``'s Mitigation 1 gate job."""
    return gate_job_body(monolith_launch_fence())


# --- Executed fence bed (#2179: hoisted from tests/test_gate_key_fences.py) ----
# Shared by tests/test_gate_key_fences.py and tests/test_gate3_prepare_fence.py,
# so the executed-fence runner is spelled once.

GATE_BASE = "main"
GATE_BRANCH = "feature"
GATE_STALE_SESSION = "9141a90d"
# The fences resolve gate_key.py through `cw resolve-installed`, which retries
# up to 10 s on a miss. Executed fences must never wait; the retry itself is
# covered by fake-clock unit tests (#3662).
RESOLVE_INSTALLED_NO_WAIT_ENV: Mapping[str, str] = {"CW_RESOLVE_INSTALLED_WAIT_S": "0"}


def link_cw_shim(bin_dir: Path) -> Path:
    """Put an executable ``cw`` shim in *bin_dir* running this interpreter's cw.

    Gate 3 calls ``cw tests-prepare`` and the gate-key fences call
    ``cw resolve-installed``; the shim keeps executed fences off any host
    ``cw`` the venv never vetted. Returns *bin_dir*.
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / "cw"
    shim.unlink(missing_ok=True)
    interpreter = shlex.quote(sys.executable)
    shim.write_text(f'#!/bin/sh\nexec {interpreter} -m cw "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    return bin_dir


def run_fence_body(
    body: str,
    *,
    cwd: Path,
    home: Path,
    gate_root: Path,
    bin_dir: Path,
    extra_env: Mapping[str, str] | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    """Run a filled fence body (or several) in one ``bash -c``."""
    env = _clean_git_env()
    env.update(
        {
            "HOME": str(home),
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
            "CW_GATE_ROOT": str(gate_root),
            "CW_SESSION": GATE_STALE_SESSION,
        }
    )
    env.update(RESOLVE_INSTALLED_NO_WAIT_ENV)
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", "-c", body],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


class GateBed:
    """One executed-fence test bed: home with the script, python3, cw, gate root."""

    def __init__(self, tmp_path: Path, *, install: bool = True) -> None:
        self.tmp_path = tmp_path
        self.home = tmp_path / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.script = install_gate_key(self.home) if install else None
        self.gate_root = tmp_path / "gate-root"
        self.gate_root.mkdir(parents=True, exist_ok=True)
        self.bin_dir = link_real_python3(tmp_path / "bin")
        link_cw_shim(self.bin_dir)

    def run(
        self,
        body: str,
        cwd: Path,
        extra_env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return run_fence_body(
            body,
            cwd=cwd,
            home=self.home,
            gate_root=self.gate_root,
            bin_dir=self.bin_dir,
            extra_env=extra_env,
        )

    def paths(self, repo: Path) -> tuple[Path, Path, Path]:
        key = gate_key_for(repo, GATE_BRANCH)
        return (
            self.gate_root / f"cw-gate-wt-{key}",
            self.gate_root / f"cw-gate-tmp-{key}",
            self.gate_root / f"cw-gate-owner-{key}.json",
        )


# What a filled job body records as its pushed head: any text serves, since the
# line is a comment that only makes the job's command text head-specific.
GATE_PUSHED_HEAD = "0" * 40


def fill_gate_fence(
    fence: str,
    test_command: str = "true",
    *,
    command: str = "true",
    more_gate_lines: str = "",
    gate_job: str = "gate_job.py",
) -> str:
    """Fill a gate fence's ``<base>``, ``<branch-name>``, ``<test_command>``,
    ``<command>``, ``<pushed-head-sha>``, ``<more_gate_lines>`` and
    ``<GATE_JOB>``."""
    return substitute_fence_placeholders(
        fence,
        {
            "base": GATE_BASE,
            "branch-name": GATE_BRANCH,
            "test_command": test_command,
            "command": command,
            "pushed-head-sha": GATE_PUSHED_HEAD,
            "more_gate_lines": more_gate_lines,
            "GATE_JOB": gate_job,
        },
    )
