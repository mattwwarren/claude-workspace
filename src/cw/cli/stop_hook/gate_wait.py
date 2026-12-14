"""Hold a headless turn open while a gate job is still running (#4267).

A gate job (``.claude/scripts/gate_job.py``) runs detached and has no time
limit, so a worker that ends its turn while one runs would strand it: the
result is collected only by polling. While the session's worktree has a live
job and nothing is staged, the Stop hook answers with the documented ``block``
decision, naming the oldest live job and the command that waits for it. A later
Stop names the next one.

Unlike the #2348 continuation nudge this is uncapped and keeps no counter: the
job ends on its own, and the block lifts with it. It does not look at
``background_tasks`` either: a parent whose subagent started the job is told to
wait with ``--wait-only`` and leave the result to that subagent.

Imports ``staged_emit`` and ``cw.gate_job_marker`` only.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

import click

from cw.cli.stop_hook.staged_emit import _peek_staged_emit_result
from cw.gate_job_marker import live_gate_jobs

if TYPE_CHECKING:
    from cw.gate_job_marker import LiveGateJob

_HEADLESS_CONTEXT_KEY = "headless"


def gate_job_block_reason(job: LiveGateJob) -> str:
    """The Stop-hook ``reason`` for one live *job*."""
    script = shlex.quote(job.script)
    name, job_id = job.name, job.job_id
    return (
        f"cw: gate job '{name}' ({job_id}) is still running, so this turn cannot "
        f"end yet. Wait for it with `python3 {script} run --job {job_id}` (Bash "
        "tool timeout 200000) and repeat while it prints CW_GATE_JOB_PENDING. If "
        "a subagent of yours started this gate, do not collect it: run "
        f"`python3 {script} run --job {job_id} --wait-only` instead, repeat "
        "while it prints CW_GATE_JOB_PENDING, and leave the result to that "
        "subagent."
    )


def block_for_live_gate_job(context: dict[str, object], cwd_value: str) -> bool:
    """Print the ``block`` decision when a gate job is live; True when printed.

    Requires a headless context, no staged ``cw result emit`` result (a staged
    result routes as before) and a live job under the hook's worktree.
    """
    if not context.get(_HEADLESS_CONTEXT_KEY):
        return False
    if _peek_staged_emit_result(context):
        return False
    jobs = live_gate_jobs(Path(cwd_value))
    if not jobs:
        return False
    click.echo(
        json.dumps({"decision": "block", "reason": gate_job_block_reason(jobs[0])})
    )
    return True
