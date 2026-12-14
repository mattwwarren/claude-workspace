"""Gate-job rule for the OpenCode IMPL and REVIEW prompts (#4268).

Leaf module with no ``cw`` imports, like ``review_severity_bar``: the OpenCode
prompt builders insert :data:`GATE_JOB_RULE` into the impl, review and
clean-review prompts. It is the prompt form of Worker Execution Discipline
rule 8 in ``.claude/commands/auto-dev.md``. The resolver names no
host-specific path, so the rendered prompt (and its pinned hash) is stable.
"""

from typing import Final

GATE_JOB_RULE: Final[str] = (
    "Gate jobs: run every quality gate and every `git push` as a gate job. "
    "Resolve the runner once with `for candidate in "
    '.claude/scripts/gate_job.py scripts/gate_job.py "$HOME/.claude/scripts/'
    'gate_job.py"; do if [ -r "$candidate" ]; then GATE_JOB="$candidate"; '
    'break; fi; done; echo "GATE_JOB=$GATE_JOB"`, and use the printed path '
    "in every later call. Start a gate with `python3 <path> run --name <gate> "
    "--command '<command>'` (`--name push` for a push), with the shell tool "
    "`timeout` at least 200000 and never `background`. While a call prints "
    "`CW_GATE_JOB_PENDING`, run the command it prints; only the "
    "`CW_GATE_JOB_DONE` line is a verdict, and its `exit=` is the gate's "
    "result. On `CW_GATE_JOB_LOST`, start the job again; on "
    "`CW_GATE_JOB_STALE`, start it once more; on a call that errored, repeat "
    "it. `CW_GATE_JOB_NOT_RUN`, a second STALE, or three errored calls in a "
    'row: emit blocked with blocker.reason "gate_not_run"; nothing passed or '
    "failed. Never finish while a job you started is pending. With no runner "
    "(an empty `GATE_JOB=`), run the command directly and record "
    "`gate_job_unavailable: <cause>` in friction_highlights; a call the shell "
    "tool cuts off at its timeout has no verdict: emit blocked with "
    'blocker.reason "gate_not_run", never a failed gate.\n'
)
