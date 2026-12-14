#!/usr/bin/env python3
"""Detached gate runner: start-or-attach a quality gate, then poll it by job id.

A gate that outlasts one tool call runs here as a detached job. The runner owns
the gate command in its own session, so a caller that times out or exits does
not end the gate. Callers poll with `run --job <id>`; the one verdict is the
`CW_GATE_JOB_DONE` line, and its exit status is the gate's own.

  gate_job.py run --name <gate> [--command '<shell string>'] [--wait-seconds F]
  gate_job.py run --job <id> [--wait-only] [--wait-seconds F]
  gate_job.py _runner <job-dir> <lock-fd>          (internal)

Markers go to stderr. The replayed gate output goes to stdout, between two copies
of the DONE (or STALE) line. Only a DONE line is a verdict: its exit= is the
gate's own status, 75 included. With no DONE line, exit 75 is not a verdict and
the marker printed says what to do next.

State lives in <git toplevel>/.cw/gate-jobs/ (gitignored). A job is live while
its flock is held by the runner. exit.json is written before that lock drops,
so exit.json present means the job exited. A job whose lock is free with no
exit.json is lost, unless its process group still has members (orphaned).

The gate runs in the caller's directory, and a job attaches only to a start call
from that same directory.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, NoReturn

# resolve(): an installed per-file symlink must still find its sibling scripts.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import gate_key
import gate_slot

if TYPE_CHECKING:
    from collections.abc import Sequence

EXIT_PENDING = 75
WAIT_SECONDS = 160.0
RUNNER_BUSY_POLL_SECONDS = 5.0
POLL_SECONDS = 0.2
LOST_LIMIT = 3
STATE_DIRNAME = ".cw/gate-jobs"
JOB_ID_RE = re.compile(r"[0-9a-f]{32}")
# Any printable word without spaces: detect-gates names a gate after its
# command word (`./gradlew`, `CI=1`). Never a path component here.
NAME_RE = re.compile(r"\S{1,256}")
SELF = Path(__file__).resolve()
SIBLING_DIR = SELF.parent
EXCLUDES = (
    ":(exclude).cw",
    ":(exclude).claude/prep-pr-state.json",
    ":(glob,exclude).claude/cw-context.json*",
)
RUNNING = "running"
ORPHANED = "orphaned"
EXITED = "exited"
LOST = "lost"
_CHILDREN: list[subprocess.Popen[bytes]] = []
_CTX: dict[str, str] = {"job": "none"}


class GateJobError(Exception):
    """A fault the caller must see as one CW_GATE_JOB_ERROR line."""

    def __init__(self, reason: str, job_id: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.job_id = job_id


def _refuse(reason: str, job_id: str | None = None) -> NoReturn:
    raise GateJobError(reason, job_id)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        del message
        _refuse("usage")


class Job(NamedTuple):
    job_id: str
    directory: Path
    data: dict[str, object]

    @property
    def name(self) -> str:
        return str(self.data["name"])

    @property
    def command(self) -> str:
        return str(self.data["command"])

    @property
    def cwd(self) -> str:
        return str(self.data.get("cwd"))

    @property
    def head(self) -> str:
        return str(self.data["head"])

    @property
    def tree(self) -> str:
        return str(self.data["tree"])

    @property
    def started(self) -> float:
        return float(str(self.data["started"]))


class _Key(NamedTuple):
    """What a start call must share with a running job to attach to it."""

    name: str
    command: str
    cwd: str
    head: str
    tree: str


class _Wait(NamedTuple):
    root: Path
    state: Path
    job: Job
    deadline: float
    superseded: bool
    wait_only: bool
    next_cmd: str


class _Choice(NamedTuple):
    job: Job | None
    superseded: bool
    verdict: int | None


# --- Output ---------------------------------------------------------------------------


def _say(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _script_cmd(*args: str) -> str:
    return " ".join(
        ["python3", shlex.quote(str(SELF)), *(shlex.quote(a) for a in args)]
    )


# --- Git ------------------------------------------------------------------------------


def _git_env() -> dict[str, str]:
    """The environment with GIT_* stripped, for this script's own git calls."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(root: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", *args], cwd=root, env=_git_env(), capture_output=True, check=True
    )
    return result.stdout


def _repo_root() -> Path | None:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        env=_git_env(),
        check=False,
    )
    if result.returncode != 0:
        return None
    return Path(result.stdout.decode().strip())


def _head(root: Path) -> str:
    return _git(root, "rev-parse", "HEAD").decode().strip()


def _tree_state(root: Path) -> str:
    """Hash of the tracked diff and untracked paths, excluding the job's state."""
    digest = hashlib.sha256()
    digest.update(
        _git(
            root,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--",
            ".",
            *EXCLUDES,
        )
    )
    digest.update(
        _git(
            root,
            "diff",
            "HEAD",
            "--binary",
            "--no-ext-diff",
            "--no-textconv",
            "--",
            ".",
            *EXCLUDES,
        )
    )
    return digest.hexdigest()


def _detect_command(cwd: str, name: str) -> str | None:
    """The command `prep_pr_state.py detect-gates` prints for *name*, or None."""
    script = SIBLING_DIR / "prep_pr_state.py"
    result = subprocess.run(
        [sys.executable, str(script), "detect-gates"],
        cwd=cwd,
        env=_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        _refuse("detect-gates-failed")
    for gate in json.loads(result.stdout).get("gates", []):
        if gate.get("name") == name:
            return str(gate["command"])
    return None


# --- State files ----------------------------------------------------------------------


def _read_json(path: Path) -> dict[str, object] | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json_atomic(path: Path, data: dict[str, object]) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, sort_keys=True))
    tmp.replace(path)


def _state_dir(root: Path) -> Path:
    state = root / STATE_DIRNAME
    state.mkdir(parents=True, exist_ok=True)
    ignore = state / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n")
    return state


def _jobs(state: Path) -> list[Job]:
    found: list[Job] = []
    for directory in state.iterdir():
        if not directory.is_dir() or not JOB_ID_RE.fullmatch(directory.name):
            continue
        data = _read_json(directory / "job.json")
        if data is not None:
            found.append(Job(directory.name, directory, data))
    return sorted(found, key=lambda job: job.started)


def _load(state: Path, job_id: str) -> Job:
    data = _read_json(state / job_id / "job.json")
    if data is None:
        _refuse("unknown-job", job_id)
    return Job(job_id, state / job_id, data)


def _registry(state: Path) -> _Registry:
    return _Registry(state)


class _Registry:
    """flock on registry.lock, held only around lookup and launch."""

    def __init__(self, state: Path) -> None:
        self._fd = os.open(state / "registry.lock", os.O_RDWR | os.O_CREAT, 0o600)

    def __enter__(self) -> None:
        fcntl.flock(self._fd, fcntl.LOCK_EX)

    def __exit__(self, *_: object) -> None:
        os.close(self._fd)


def _loss_counts(state: Path) -> dict[str, int]:
    data = _read_json(state / "lost.json") or {}
    return {str(k): int(str(v)) for k, v in data.items()}


def _set_loss(state: Path, name: str, count: int) -> None:
    counts = _loss_counts(state)
    counts[name] = count
    _write_json_atomic(state / "lost.json", dict(counts))


def _bump_loss(state: Path, job: Job) -> int:
    """Count one loss for *job*'s gate, once per job. Caller holds the registry."""
    counts = _loss_counts(state)
    if not (job.directory / "lost").exists():
        (job.directory / "lost").write_text("lost\n")
        counts[job.name] = counts.get(job.name, 0) + 1
        _set_loss(state, job.name, counts[job.name])
    return counts.get(job.name, 0)


# --- Liveness -------------------------------------------------------------------------


def _lock_held(directory: Path) -> bool:
    try:
        fd = os.open(directory / "lock", os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _boot_id(token: str | None) -> str | None:
    """The boot id inside a /proc start token; None for any other token."""
    if token is None or not token.startswith("proc:"):
        return None
    return token.split(":")[1]


def _group_recycled(process: dict[str, object]) -> bool:
    """Whether the recorded pgid now provably belongs to some other group.

    True after a reboot, and when the leader pid exists with another start
    token. Anything that cannot be read counts as still this job's group.
    """
    stored = process.get("token")
    if not isinstance(stored, str):
        return False
    probe = gate_key.Probe()
    boot = _boot_id(stored)
    now = _boot_id(gate_key.process_start_token(os.getpid(), probe))
    if boot is not None and now is not None and boot != now:
        return True
    leader = gate_key.foreign_start_token(int(str(process["pid"])), probe)
    return leader is not None and leader != stored


def _group_alive(directory: Path) -> bool:
    process = _read_json(directory / "process.json")
    if process is None or _group_recycled(process):
        return False
    try:
        os.killpg(int(str(process["pgid"])), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _observe(job: Job) -> str:
    if (job.directory / "exit.json").exists():
        return EXITED
    if _lock_held(job.directory):
        return RUNNING
    if (job.directory / "exit.json").exists():
        return EXITED
    return ORPHANED if _group_alive(job.directory) else LOST


def _pgid(job: Job) -> str:
    process = _read_json(job.directory / "process.json")
    return str(process["pgid"]) if process and "pgid" in process else "unknown"


def _reap() -> None:
    for child in _CHILDREN:
        child.poll()
    _CHILDREN[:] = [child for child in _CHILDREN if child.returncode is None]


# --- Launch ---------------------------------------------------------------------------


def _launch(state: Path, key: _Key) -> Job:
    job_id = uuid.uuid4().hex
    directory = state / job_id
    directory.mkdir()
    lock_fd = os.open(directory / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    data: dict[str, object] = {
        "id": job_id,
        "name": key.name,
        "command": key.command,
        "cwd": key.cwd,
        "script": str(SELF),
        "head": key.head,
        "tree": key.tree,
        "started": time.time(),
    }
    _write_json_atomic(directory / "job.json", data)
    _CTX["job"] = job_id
    with (directory / "output.log").open("wb") as output:
        child = subprocess.Popen(
            [sys.executable, str(SELF), "_runner", str(directory), str(lock_fd)],
            cwd=key.cwd,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            pass_fds=(lock_fd,),
            start_new_session=True,
        )
    _CHILDREN.append(child)
    os.close(lock_fd)
    _say(f"CW_GATE_JOB_STARTED job={job_id} gate={key.name}")
    return Job(job_id, directory, data)


def _runner(job_dir: str, lock_arg: str) -> int:
    """Hold the job lock, run the gate, record its status. Internal entry point."""
    directory = Path(job_dir)
    lock_fd = int(lock_arg)
    os.set_inheritable(lock_fd, False)
    data = _read_json(directory / "job.json")
    if data is None:
        return 1
    probe = gate_key.Probe()
    _write_json_atomic(
        directory / "process.json",
        {
            "pid": os.getpid(),
            "pgid": os.getpgrp(),
            "token": gate_key.process_start_token(os.getpid(), probe),
        },
    )
    code = gate_slot.run(
        str(data["command"]),
        gate=str(data["name"]),
        busy_poll_seconds=RUNNER_BUSY_POLL_SECONDS,
    )
    _write_json_atomic(directory / "exit.json", {"code": code})
    # Any recorded exit ends the run of losses, including one no poll watched.
    with _registry(directory.parent):
        _set_loss(directory.parent, str(data["name"]), 0)
    os.close(lock_fd)
    return 0


# --- Waiting and verdicts -------------------------------------------------------------


def _start_cmd(name: str, command: str) -> str:
    return _script_cmd("run", "--name", name, "--command", command)


def _pending(wait: _Wait, *, superseded: bool, orphaned: bool) -> int:
    job = wait.job
    elapsed = int(time.time() - job.started)
    flags = (" superseded=1" if superseded else "") + (
        " orphaned=1" if orphaned else ""
    )
    _say(
        f"CW_GATE_JOB_PENDING job={job.job_id} gate={job.name} "
        f"elapsed_s={elapsed} pgid={_pgid(job)}{flags}"
    )
    _say(wait.next_cmd)
    return EXIT_PENDING


def _lose(wait: _Wait) -> int:
    """Record one loss for the job and print LOST, or NOT_RUN at the limit."""
    with _registry(wait.state):
        count = _bump_loss(wait.state, wait.job)
        if count >= LOST_LIMIT:
            _set_loss(wait.state, wait.job.name, 0)
            _say(f"CW_GATE_JOB_NOT_RUN gate={wait.job.name} lost={count}")
        else:
            _say(
                f"CW_GATE_JOB_LOST job={wait.job.job_id} gate={wait.job.name} "
                f"lost={count}/{LOST_LIMIT}"
            )
    return EXIT_PENDING


def _report(line: str, output: str) -> None:
    """The replayed gate output between two copies of its marker line."""
    _say(line)
    sys.stdout.write(output)
    sys.stdout.flush()
    _say(line)


def _claim(job: Job) -> bool:
    """Take the job's one verdict; False when an earlier call already did."""
    try:
        os.close(
            os.open(
                job.directory / "collected", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
            )
        )
    except FileExistsError:
        return False
    return True


def _collect(wait: _Wait) -> int:
    """Print the job's one verdict: DONE, STALE or COLLECTED.

    Everything that can fail is read before the claim, so a fault leaves the
    verdict for the next poll.
    """
    job = wait.job
    exit_data = _read_json(job.directory / "exit.json")
    if exit_data is None or not isinstance(exit_data.get("code"), int):
        _refuse("exit-unreadable", job.job_id)
    code = int(str(exit_data["code"]))
    head_changed = _head(wait.root) != job.head
    tree_changed = not head_changed and _tree_state(wait.root) != job.tree
    log = job.directory / "output.log"
    output = log.read_text(errors="replace") if log.exists() else ""
    if not _claim(job):
        _say(f"CW_GATE_JOB_COLLECTED job={job.job_id}")
        return EXIT_PENDING
    who = f"job={job.job_id} gate={job.name}"
    if head_changed or (tree_changed and code == 0):
        changed = "head" if head_changed else "tree"
        _report(
            f"CW_GATE_JOB_STALE {who} changed={changed} exit={code} log={log}", output
        )
        return EXIT_PENDING
    _report(
        f"CW_GATE_JOB_DONE {who} exit={code} "
        f"tree_changed={int(tree_changed)} log={log}",
        output,
    )
    return code


def _await(wait: _Wait) -> int | None:
    """Block until the job ends or the window closes.

    Returns the verdict code, or None when a superseded job ended and the caller
    should start again for the current key.
    """
    while True:
        status = _observe(wait.job)
        if status == EXITED:
            # Any recorded exit ends the run of losses, whatever it reports.
            with _registry(wait.state):
                _set_loss(wait.state, wait.job.name, 0)
            if wait.superseded:
                return None
            if wait.wait_only:
                _say(f"CW_GATE_JOB_FINISHED job={wait.job.job_id} gate={wait.job.name}")
                return EXIT_PENDING
            return _collect(wait)
        if status == LOST:
            if wait.wait_only:
                _say(f"CW_GATE_JOB_FINISHED job={wait.job.job_id} gate={wait.job.name}")
                return EXIT_PENDING
            if wait.superseded:
                with _registry(wait.state):
                    _bump_loss(wait.state, wait.job)
                return None
            return _lose(wait)
        if time.monotonic() >= wait.deadline:
            return _pending(
                wait,
                superseded=wait.superseded,
                orphaned=status == ORPHANED,
            )
        _reap()
        time.sleep(POLL_SECONDS)


def _select(state: Path, key: _Key) -> _Choice:
    """Attach to a running job for this key, wait on a superseded one, or launch."""
    running: list[Job] = []
    with _registry(state):
        _CTX["job"] = "unknown"
        for job in _jobs(state):
            if job.name != key.name:
                continue
            status = _observe(job)
            if status == EXITED:
                continue
            if status == LOST:
                if _bump_loss(state, job) >= LOST_LIMIT:
                    _set_loss(state, key.name, 0)
                    _CTX["job"] = "none"
                    _say(f"CW_GATE_JOB_NOT_RUN gate={key.name} lost={LOST_LIMIT}")
                    return _Choice(None, False, EXIT_PENDING)
                continue
            running.append(job)
        for job in running:
            if _Key(job.name, job.command, job.cwd, job.head, job.tree) == key:
                _CTX["job"] = job.job_id
                return _Choice(job, False, None)
        if running:
            # Another key's run: its id must not be offered for collection.
            return _Choice(running[0], True, None)
        _CTX["job"] = "none"
        return _Choice(_launch(state, key), False, None)


def _prior_job(root: Path, name: str, command: str, cwd: str) -> str:
    """The `job=` field for a fault in a start call that has chosen no job yet.

    The id of a running job of *name* only when that job runs *command* in *cwd*;
    `none` when no job of *name* runs (or there is no registry); `unknown` when
    another command or directory runs under the name, or the scan itself fails.
    Such a job is never offered, because polling its id would report its verdict.
    """
    state = root / STATE_DIRNAME
    try:
        if not state.is_dir():
            return "none"
        running = [
            job
            for job in _jobs(state)
            if job.name == name and _observe(job) in (RUNNING, ORPHANED)
        ]
        if not running:
            return "none"
        for job in running:
            if job.command == command and job.cwd == cwd:
                return job.job_id
    except (OSError, ValueError, KeyError, TypeError):
        return "unknown"
    return "unknown"


def _start(root: Path, cwd: str, name: str, command: str, wait_seconds: float) -> int:
    state = _state_dir(root)
    deadline = time.monotonic() + wait_seconds
    start_cmd = _start_cmd(name, command)
    while True:
        _CTX["job"] = _prior_job(root, name, command, cwd)
        key = _Key(name, command, cwd, _head(root), _tree_state(root))
        choice = _select(state, key)
        if choice.verdict is not None:
            return choice.verdict
        if choice.job is None:
            _refuse("launch-failed")
        job = choice.job
        # Only a superseded wait repeats the start call: printing it for this
        # key's own job would launch a second run once that job had exited.
        next_cmd = (
            start_cmd if choice.superseded else _script_cmd("run", "--job", job.job_id)
        )
        wait = _Wait(root, state, job, deadline, choice.superseded, False, next_cmd)
        code = _await(wait)
        if code is not None:
            return code


def _poll(root: Path, job_id: str, wait_seconds: float, wait_only: bool) -> int:
    state = _state_dir(root)
    job = _load(state, job_id)
    flags = ("--wait-only",) if wait_only else ()
    wait = _Wait(
        root,
        state,
        job,
        time.monotonic() + wait_seconds,
        False,
        wait_only,
        _script_cmd("run", "--job", job_id, *flags),
    )
    code = _await(wait)
    return EXIT_PENDING if code is None else code


# --- CLI ------------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(description="Run a quality gate as a detached job.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    # No abbreviations: the guards recognise only the full option names.
    run = sub.add_parser("run", help="start or poll a gate job", allow_abbrev=False)
    run.add_argument("--name", help="gate name exactly as detect-gates prints it")
    run.add_argument("--command", help="shell string to run as `bash -c <string>`")
    run.add_argument("--job", help="poll an existing job by id")
    run.add_argument("--wait-only", action="store_true", help="wait without collecting")
    run.add_argument("--wait-seconds", type=float, default=WAIT_SECONDS)
    internal = sub.add_parser("_runner")
    internal.add_argument("job_dir")
    internal.add_argument("lock_fd")
    return parser


def _run(args: argparse.Namespace) -> int:
    if args.job is None and (args.name is None or args.wait_only):
        _refuse("usage")
    if args.job is not None and not JOB_ID_RE.fullmatch(args.job):
        _refuse("usage")
    if args.job is not None:
        _CTX["job"] = args.job
    root = _repo_root()
    if root is None:
        _refuse("not-a-git-repo")
    if args.job is not None:
        return _poll(root, args.job, args.wait_seconds, args.wait_only)
    if not (NAME_RE.fullmatch(args.name) and args.name.isprintable()):
        _refuse("bad-name")
    # Gate detection and `gate-pass` resolve from the caller's directory, so the
    # gate runs there too; the toplevel only places the state and keys the tree.
    cwd = str(Path.cwd())
    command = args.command
    if command is None:
        # A detection fault reports `none` only when no job of the name runs.
        _CTX["job"] = _prior_job(root, args.name, "", cwd)
        command = _detect_command(cwd, args.name)
    _CTX["job"] = _prior_job(root, args.name, command or "", cwd)
    if not command:
        _refuse("unknown-gate")
    return _start(root, cwd, args.name, command, args.wait_seconds)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Every fault prints one CW_GATE_JOB_ERROR line."""
    _CTX["job"] = "none"
    try:
        args = _build_parser().parse_args(argv)
        if args.cmd == "_runner":
            return _runner(args.job_dir, args.lock_fd)
        return _run(args)
    except GateJobError as exc:
        _say(f"CW_GATE_JOB_ERROR reason={exc.reason} job={exc.job_id or _CTX['job']}")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        _say(f"CW_GATE_JOB_ERROR reason=fault job={_CTX['job']}")
    return EXIT_PENDING


if __name__ == "__main__":
    sys.exit(main())
