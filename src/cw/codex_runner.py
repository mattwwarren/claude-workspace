"""RFC 0005 F1 — codex subprocess runner for CodexExecutor.

Parallel to the opencode runner seam. The codex review delegates each
per-role ``codex exec`` invocation to a CodexRunner so tests can drive every
disposition (exit code, timeout, stderr) without spawning a real subprocess.

:func:`build_codex_exec_argv` is the one builder of a stage turn's argv (#4594).

A second, distinct seam lives here too (RFC 0014 A2, #2388): the job launcher
``RealCodexJobRunner`` plus ``build_codex_run_argv``/``build_codex_run_env``,
which ``CodexExecutor.spawn()`` uses to start the whole review as a detached
``cw codex run`` subprocess. That subprocess then drives the per-role
``CodexRunner`` calls itself. This module must never import ``cw.codex_driver``:
``cw.executor`` imports it, and ``cw.executor`` must never reach the driver
(D-1, the process boundary).
"""

from __future__ import annotations

import dataclasses
import os
import subprocess
import sys
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from cw._text import redact, withhold_secret_lines
from cw.executor_launch import _launch_logged_subprocess
from cw.worktree import apply_worker_tmpdir

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.models.usage import UsageStage

# Per-run output of the detached ``cw codex run`` job. Private: harvest never
# parses it — reconcile/local's codex branch (A1) decides from git and audit
# facts, not from a log.
_CODEX_DRIVER_LOG_RELATIVE_PATH: Path = Path(".cw", "codex_driver.log")

# Mirrors ``cw.codex_driver.STAGE_REVIEW``; not imported, to keep this module
# (imported by ``cw.executor.codex``) from ever reaching ``cw.codex_driver``.
_CODEX_RUN_STAGE_REVIEW = "review"

# The JSONL event stream and the no-rollout flags, emitted together by every
# argv that wants its usage read (#3063). One definition for the stage builder
# below and the tracker-IO builder; the flag-rejection retries strip exactly
# this pair. A fix turn takes ``_JSON_FLAG`` alone: it keeps its rollouts.
_JSON_FLAG = "--json"
_EPHEMERAL_FLAG = "--ephemeral"
_AUDIT_ARGV_FLAGS = (_JSON_FLAG, _EPHEMERAL_FLAG)


def _reasoning_effort_argv(reasoning_effort: str | None) -> list[str]:
    """Return the ``-c model_reasoning_effort=<value>`` pin, or nothing.

    A ``-c`` override beats ``~/.codex/config.toml``; ``None`` emits nothing, so
    the effort the developer's codex configuration sets (or codex's built-in
    default) applies.
    """
    if reasoning_effort is None:
        return []
    return ["-c", f"model_reasoning_effort={reasoning_effort}"]


def build_codex_exec_argv(
    *,
    model: str | None,
    reasoning_effort: str | None,
    schema_path: Path | None = None,
    output_path: Path | None = None,
    add_dir: str | None = None,
    ephemeral: bool = True,
) -> list[str]:
    """Return the ``codex exec`` argv of one stage turn (the prompt goes on stdin).

    The one builder for every codex stage launch (#4594, RFC 0028 S1): PLAN,
    IMPL, FINALIZE, reviewer roles, plan stations, the engine turns and the fix
    loop. Only the tracker courier (:mod:`cw.tracker_io`) builds its own.

    The turn runs under the developer's own codex configuration: cw passes no
    ``--sandbox`` or approval override (#4253) and no MCP server, app or tool
    override, so the project instructions, MCP servers and feature settings that
    configuration loads are the ones the turn gets. *model* and
    *reasoning_effort* are passed only when set.

    ``--json`` prints the JSONL event stream the usage and failure readers
    parse. *ephemeral* adds ``--ephemeral``, which keeps a one-shot turn from
    persisting a resumable session file; a fix cycle passes ``False`` to keep
    its rollout. *schema_path* and *output_path* add ``--output-schema`` and
    ``-o``; a turn whose result is a file or a worktree edit leaves both unset.
    *add_dir* grants one more writable directory. No ``--skip-git-repo-check``:
    every stage turn runs in the ticket worktree.
    """
    argv = ["codex", "exec", _JSON_FLAG]
    if ephemeral:
        argv.append(_EPHEMERAL_FLAG)
    argv += _reasoning_effort_argv(reasoning_effort)
    if schema_path is not None:
        argv += ["--output-schema", str(schema_path)]
    if output_path is not None:
        argv += ["-o", str(output_path)]
    if model:
        argv += ["-m", model]
    if add_dir is not None:
        argv += ["--add-dir", add_dir]
    return argv


def build_codex_run_argv(
    *,
    ticket_id: str,
    session_id: str,
    wall_clock_budget_seconds: int | None,
    stage: str = _CODEX_RUN_STAGE_REVIEW,
) -> list[str]:
    """Return the argv that runs the codex stage as ``cw codex run``.

    *stage* defaults to review (#3054); the executor passes the stage it was
    spawned for (review or plan, #3060).

    ``sys.executable -m cw`` rather than resolving a ``cw`` binary on PATH
    (contrast ``cw.watchdog._resolve_cw_executable_path``, which serves a
    systemd/launchd unit written ahead of time with no inherited PATH): the
    parent here IS a running ``cw`` process, so its own interpreter already
    has the package importable.
    """
    argv = [
        sys.executable,
        "-m",
        "cw",
        "codex",
        "run",
        ticket_id,
        "--stage",
        stage,
        "--session-id",
        session_id,
    ]
    if wall_clock_budget_seconds is not None:
        argv.extend(["--wall-clock-budget-seconds", str(wall_clock_budget_seconds)])
    return argv


def build_codex_run_env(worktree: Path) -> dict[str, str]:
    """Return the full parent environment for the ``cw codex run`` job.

    The subprocess is another ``cw`` process: it must resolve the same
    ``CONFIG_DIR``/``STATE_DIR`` (``cw.config`` derives them from ``XDG_CONFIG_HOME``/
    ``XDG_DATA_HOME`` at import time) as the parent ``cw dev-queue serve``.
    The in-process review's ``codex exec`` calls already inherited the full
    serve environment unfiltered; narrowing it here would silently change what
    ``codex exec`` can see.

    The one exception: TMPDIR/TMP/TEMP are force-set to *worktree*'s own
    scratch dir via :func:`cw.worktree.apply_worker_tmpdir` (#2470).
    Individual roles inherit this value. One-turn engines override it (#4437).
    """
    env = dict(os.environ)
    apply_worker_tmpdir(env, worktree)
    return env


class RealCodexJobRunner:
    """Launches the detached ``cw codex run`` job (RFC 0014 A2, #2388).

    Satisfies ``cw.executor.core.FireAndForgetRunner`` structurally; not
    imported, so this module stays free of the executor package. Output goes
    to ``.cw/codex_driver.log`` in the worktree, and the child gets its own
    session (``start_new_session=True``) so it outlives a serve restart.
    """

    def launch(
        self,
        worktree: Path,
        argv: list[str],
        env: dict[str, str],
    ) -> subprocess.Popen[bytes]:
        return _launch_logged_subprocess(
            worktree, argv, env, _CODEX_DRIVER_LOG_RELATIVE_PATH
        )


@dataclasses.dataclass
class CodexRunResult:
    """Outcome of a single codex subprocess invocation."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    # Contents of the file at the argv "-o" path, read after the process
    # exits. None when the flag was absent, the file was never written, or
    # it could not be read (issue #1203).
    output_file_content: str | None = None
    # What a timed-out process had printed when it was killed (#4603), for the
    # diagnostics only: stdout stays "" so nothing parses a cut-off stream.
    partial_stdout: str = ""


def _partial_text(captured: bytes | None) -> str:
    """A killed process's captured bytes as text (bytes even in text mode)."""
    return (captured or b"").decode("utf-8", errors="replace")


def _read_output_file(argv: list[str]) -> str | None:
    """Return the contents of the file following "-o" in *argv*, or None.

    Returns None when "-o" is absent from argv, has no following element, the
    target file cannot be read (missing, permissions, etc.), or its bytes
    aren't valid UTF-8 — the caller treats None as "no structured output
    available". The content originates from an external process (codex), so
    a decode failure is a real possibility, not just a missing-file case.
    """
    if "-o" not in argv:
        return None
    idx = argv.index("-o")
    if idx + 1 >= len(argv):
        return None
    output_path = Path(argv[idx + 1])
    try:
        return output_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


@runtime_checkable
class CodexRunner(Protocol):
    """Testability seam for the codex subprocess invocation."""

    def run(
        self,
        worktree: Path,
        argv: list[str],
        timeout_seconds: int | None,
        *,
        stdin: str | None = None,
    ) -> CodexRunResult:
        """Spawn the codex process and return its outcome.

        *stdin*, when set, is written to the process's standard input (used to
        feed a materialized reviewer prompt to ``codex exec``); when ``None``,
        the process gets ``/dev/null`` on stdin (the pre-#1236 behavior).
        """
        ...


@runtime_checkable
class RelabelableRunner(Protocol):
    """A runner that attributes its turns to a usage stage and role (#3063).

    Implemented by ``cw.codex_usage.RecordingRunner``. Every other runner
    (:class:`RealCodexRunner`, the fakes) is not relabelable, so
    :func:`relabeled` returns it unchanged.
    """

    def relabel(self, kind: UsageStage | None, role: str | None) -> CodexRunner:
        """Return a runner recording under *kind* and *role* (``None`` keeps)."""
        ...


def relabeled(
    runner: CodexRunner,
    kind: UsageStage | None = None,
    *,
    role: str | None = None,
) -> CodexRunner:
    """Return *runner* re-labelled for usage attribution, or *runner* unchanged.

    The accumulator rides inside the one ``runner`` already threaded to every
    launch site, so each site re-labels it with one expression instead of
    growing a parameter. A runner that is not a recording runner is a no-op,
    which is why ``FakeCodexRunner`` and ``ScriptedCodexRunner`` need no change.
    """
    if isinstance(runner, RelabelableRunner):
        return runner.relabel(kind, role)
    return runner


# Scoped to one engine turn, including a possible audit retry through the
# usage-recording wrapper. Never mutate the driver's process environment.
engine_tmpdir: ContextVar[Path | None] = ContextVar("engine_tmpdir", default=None)


class RealCodexRunner:
    """Production implementation: spawns codex as a real subprocess."""

    def run(
        self,
        worktree: Path,
        argv: list[str],
        timeout_seconds: int | None,
        *,
        stdin: str | None = None,
    ) -> CodexRunResult:
        env = None
        if (scratch := engine_tmpdir.get()) is not None:
            env = dict(
                os.environ, TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch)
            )
        try:
            proc = subprocess.Popen(
                argv,
                env=env,
                cwd=worktree,
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except FileNotFoundError:
            return CodexRunResult(
                returncode=127,
                stdout="",
                stderr=f"{argv[0]}: command not found",
                timed_out=False,
            )
        try:
            stdout, stderr = proc.communicate(input=stdin, timeout=timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            # __exit__ closes the pipes without reading them (a grandchild may
            # still hold the write ends), then reaps the child.
            with proc:
                return CodexRunResult(
                    returncode=-1,
                    stdout="",
                    stderr="",
                    timed_out=True,
                    partial_stdout=_partial_text(exc.stdout),
                )
        return CodexRunResult(
            returncode=proc.returncode,
            stdout=stdout,
            # Withhold next-line values, then redact, both before the cut: a cut
            # inside a secret leaves a value fragment. Cap in-memory allocation;
            # caller applies a tighter cap before persisting.
            stderr=redact(withhold_secret_lines(stderr))[-4000:],
            timed_out=False,
            output_file_content=_read_output_file(argv),
        )


class FakeCodexRunner:
    """Test double: records invocation details; returns configurable results.

    Mirrors FakeFireAndForgetRunner in cw.executor.core. *side_effect*, when
    set, is called with the run's working directory during each call, before
    the result is returned: it stands in for whatever the real subprocess
    might write there (the read-only guard cases, #4249), as
    ``FakeClaudeRunner`` does.
    """

    def __init__(
        self,
        *,
        returncode: int = 0,
        stdout: str = "",
        stderr: str = "",
        timed_out: bool = False,
        simulate_timeout: bool = False,
        output_file_content: str | None = None,
        side_effect: Callable[[Path], None] | None = None,
    ) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.timed_out = timed_out
        self.simulate_timeout = simulate_timeout
        self.output_file_content = output_file_content
        self.side_effect = side_effect
        self.calls: list[dict[str, object]] = []

    def run(
        self,
        worktree: Path,
        argv: list[str],
        timeout_seconds: int | None,
        *,
        stdin: str | None = None,
    ) -> CodexRunResult:
        self.calls.append(
            {
                "argv": list(argv),
                "cwd": worktree,
                "timeout": timeout_seconds,
                "stdin": stdin,
            }
        )
        if self.side_effect is not None:
            self.side_effect(worktree)
        if self.simulate_timeout:
            return CodexRunResult(returncode=-1, stdout="", stderr="", timed_out=True)
        return CodexRunResult(
            returncode=self.returncode,
            stdout=self.stdout,
            stderr=self.stderr,
            timed_out=self.timed_out,
            output_file_content=self.output_file_content,
        )
