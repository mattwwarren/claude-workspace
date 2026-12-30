"""The IMPL re-entry staleness check, run by cw (#3529, RFC 0018 C2).

The Claude-native Pre-Stage Detector Guard decides whether an
``Auto-Dev-Stage: impl-complete`` HEAD is still authoritative by running
``check_impl_guard_staleness.py`` against the per-arrival
``regressed_into_stage`` marker. cw runs the same script for the codex lane
(:func:`check_staleness`). A ticket comment never makes the branch stale (#4654).

The regress signal (:func:`regress_signal`) is the marker read from
``.claude/cw-context.json`` (the stored row's marker is cleared at spawn
success, so the detached driver's row never carries it), else the durable
``task.finalize_regress_branch_head`` while HEAD still equals it. That field is
cleared only by the REVIEW repeat read-and-clear, so unbounded it would make
every later IMPL re-entry look like a regress; the HEAD-equality bound is the
dispatch backstop's own (``cw.dispatch.impl_gates``).
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from cw._git import git_clean_env, git_output
from cw.branch_ahead import current_head_sha
from cw.models import HOOK_CONTEXT_RELATIVE_PATH
from cw.stage_verification.impl_block import IMPL_FAILED, ImplBlock
from cw.stage_verification.impl_gates import resolve_guard_script
from cw.stage_verification.posted_text import redact_and_cap, redacted_tail

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import TicketTask

SCRIPT_NAME: Final = "check_impl_guard_staleness.py"
#: ``# cw-script-version: N`` minimum (the version table in ``auto-dev-impl.md``).
MIN_SCRIPT_VERSION: Final = 3
SCRIPT_ABSENT_FRICTION: Final = "check_impl_guard_staleness: script absent, skipped"
CHECK_FAILED_FRICTION: Final = "impl_guard_staleness_check_failed"
#: The regress signal for a row reached by a regress into IMPL.
REGRESS_IMPL: Final = "impl"

_REASON_REGRESSED: Final = "regressed_to_impl"
_EXIT_OK: Final = 0
_EXIT_USAGE: Final = 2


@dataclass(frozen=True)
class Staleness:
    """The staleness verdict: stale or not, and why."""

    stale: bool = False
    reasons: tuple[str, ...] = ()
    friction: tuple[str, ...] = ()
    block: ImplBlock | None = None


def read_regressed_into_stage(worktree: Path) -> str:
    """``queue_metadata.regressed_into_stage`` from ``.claude/cw-context.json``.

    ``""`` when the file is absent, unreadable, not a JSON object, or carries no
    non-empty string there.
    """
    try:
        raw = (worktree / HOOK_CONTEXT_RELATIVE_PATH).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    metadata = data.get("queue_metadata")
    if not isinstance(metadata, dict):
        return ""
    marker = metadata.get("regressed_into_stage")
    return marker if isinstance(marker, str) else ""


def regress_signal(task: TicketTask, worktree: Path, *, merge_present: bool) -> str:
    """The regress marker, else ``"impl"`` while the durable regress field counts.

    The durable ``finalize_regress_branch_head`` counts while HEAD still equals
    it, while ``MERGE_HEAD`` is present, or when HEAD cannot be read (fail
    closed). Otherwise ``""``.
    """
    marker = read_regressed_into_stage(worktree)
    if marker:
        return marker
    recorded = task.finalize_regress_branch_head
    if recorded is None:
        return ""
    head = current_head_sha(worktree)
    if merge_present or head is None or head == recorded:
        return REGRESS_IMPL
    return ""


def _stale_marker_block(path: Path) -> ImplBlock:
    return ImplBlock(
        IMPL_FAILED,
        f"Pre-Stage Detector Guard: HEADLESS BLOCK — {SCRIPT_NAME} at {path} — "
        f"missing/stale cw-script-version marker (need >= {MIN_SCRIPT_VERSION})",
    )


def _failed(why: str) -> Staleness:
    return Staleness(
        block=ImplBlock(
            IMPL_FAILED, f"the staleness script {SCRIPT_NAME} failed: {why}"
        )
    )


def _friction_only(friction: str, signal: str) -> Staleness:
    """Friction without a script verdict; a regress *signal* still makes it stale.

    cw computes the regress signal itself, so a script that is absent or exits 2
    cannot erase it: the branch regressed into IMPL resumes instead of advancing.
    """
    if signal:
        return Staleness(stale=True, reasons=(_REASON_REGRESSED,), friction=(friction,))
    return Staleness(friction=(friction,))


def _run_script(
    worktree: Path, script: Path, head_at: str, signal: str
) -> subprocess.CompletedProcess[str] | str:
    """The script's completed run, or why it did not run."""
    argv = [
        sys.executable,
        str(script),
        "--head-commit-at",
        head_at,
        "--regressed-into-stage",
        signal,
    ]
    try:
        return subprocess.run(
            argv,
            cwd=worktree,
            env=git_clean_env(),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return redact_and_cap(str(exc))


def _verdict(stdout: str) -> dict[str, Any] | None:
    try:
        data = json.loads(stdout)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _judge(verdict: dict[str, Any]) -> Staleness:
    """The effective verdict: a regress reason is the only one that counts."""
    raw = verdict.get("reasons")
    if isinstance(raw, list) and _REASON_REGRESSED in raw:
        return Staleness(stale=True, reasons=(_REASON_REGRESSED,))
    return Staleness()


def _execute(worktree: Path, script: Path, signal: str) -> Staleness:
    """Run the script and judge its verdict."""
    try:
        head_at = git_output(
            ["log", "-1", "--format=%cI", "HEAD"], cwd=worktree
        ).strip()
    except (subprocess.CalledProcessError, OSError) as exc:
        why = redact_and_cap(str(exc))
        return _failed(f"HEAD's commit date could not be read: {why}")
    done = _run_script(worktree, script, head_at, signal)
    if isinstance(done, str):
        return _failed(f"it did not run: {done}")
    if done.returncode == _EXIT_USAGE:
        return _friction_only(CHECK_FAILED_FRICTION, signal)
    verdict = _verdict(done.stdout) if done.returncode == _EXIT_OK else None
    if verdict is None:
        tail = redacted_tail(done.stderr)
        return _failed(f"exit {done.returncode} without a valid verdict: {tail}")
    return _judge(verdict)


def check_staleness(worktree: Path, *, signal: str) -> Staleness:
    """Run the staleness script; only a regress into IMPL makes the branch stale.

    An absent script is friction and not stale (fail open, as the Claude
    contract) unless *signal* is non-empty: cw computed the regress itself, so
    the verdict is stale (``regressed_to_impl``) with the friction attached. A
    script whose marker is missing or below the minimum is a
    ``Pre-Stage Detector Guard: HEADLESS BLOCK`` block. Exit 2 is friction and
    not stale, with the same *signal* exception. Any other exit, unparseable
    output, or a script that did not run is an ``impl_failed`` block.
    """
    script = resolve_guard_script(worktree, SCRIPT_NAME, MIN_SCRIPT_VERSION)
    if script.path is None:
        return _friction_only(SCRIPT_ABSENT_FRICTION, signal)
    if not script.marker_ok:
        return Staleness(block=_stale_marker_block(script.path))
    return _execute(worktree, script.path, signal)
