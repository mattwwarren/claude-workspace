"""Run a client's ``worktree_setup`` commands once in a worktree.

Two callers share this: dispatch, before a ticket's first worker spawns
(:mod:`cw.dispatch.claim.worktree_setup`), and ``cw worktree setup``, which an
isolation reviewer runs in its own worktree (#4389).

``ClientConfig.worktree_setup`` holds argv lists, run in order. A marker under
the worktree's ``.cw/`` holds a digest of the commands, so a later run in the
same worktree skips them and an edited list runs again.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import TYPE_CHECKING, Final, NamedTuple

from cw.declared_command import CommandWatch, run_declared_command

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

# The logger name operators already filter on (#4445).
_log = logging.getLogger("cw.dispatch")

_MARKER_RELATIVE_PATH: Final = ".cw/worktree-setup.done"
_LOG_RELATIVE_PATH: Final = ".cw/worktree-setup.log"


class SetupOutcome(NamedTuple):
    """What :func:`prepare_worktree` did.

    *attempted* is False when the marker already vouched for the worktree.
    *failure* never carries command output.
    """

    attempted: bool
    failure: str | None = None


def prepare_worktree(
    commands: Sequence[Sequence[str]],
    worktree: Path,
    *,
    label: str,
    env: dict[str, str],
) -> SetupOutcome:
    """Run *commands* in *worktree* unless its marker matches them.

    *label* names the run in the log lines; *env* is the commands' environment.
    """
    digest = hashlib.sha256(json.dumps(commands).encode()).hexdigest()
    marker = worktree / _MARKER_RELATIVE_PATH
    try:
        if _recorded_digest(marker) == digest:
            return SetupOutcome(attempted=False)
        marker.parent.mkdir(exist_ok=True)
        # Why: a failed run of edited commands can undo what the old ones set
        # up, so the old digest must not vouch for the worktree any more.
        marker.unlink(missing_ok=True)
        failure = _run_commands(commands, worktree, label=label, env=env)
        if failure is None:
            marker.write_text(digest, encoding="utf-8")
    except OSError as exc:
        failure = f"worktree_setup files under {marker.parent} are unusable: {exc}"
    return SetupOutcome(attempted=True, failure=failure)


def _recorded_digest(marker: Path) -> str | None:
    try:
        return marker.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None


def _run_commands(
    commands: Sequence[Sequence[str]],
    worktree: Path,
    *,
    label: str,
    env: dict[str, str],
) -> str | None:
    """Run every command in order; the failure message of the first that fails."""
    log_path = worktree / _LOG_RELATIVE_PATH
    total = len(commands)
    for index, argv in enumerate(commands, start=1):
        # argv[0] only: later arguments may hold a credential.
        position = f"{index}/{total} ({argv[0]})"

        def _log_start(pgid: int, _argv0: str, position: str = position) -> None:
            _log.info(
                "dispatch: worktree_setup for %s started command %s pgid=%d log=%s",
                label,
                position,
                pgid,
                log_path,
            )

        started = time.monotonic()
        try:
            outcome = run_declared_command(
                argv,
                cwd=worktree,
                env=env,
                timeout=None,
                watch=CommandWatch(output_path=log_path, on_start=_log_start),
            )
        except OSError as exc:
            return f"worktree_setup command {position} did not run: {exc}"
        _log.info(
            "dispatch: worktree_setup for %s finished command %s exit=%s elapsed=%.1fs",
            label,
            position,
            outcome.returncode,
            time.monotonic() - started,
        )
        if outcome.returncode != 0:
            return (
                f"worktree_setup command {position} exit {outcome.returncode};"
                f" output in {log_path}"
            )
    return None
