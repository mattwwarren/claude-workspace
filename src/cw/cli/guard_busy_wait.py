"""The ``cw guard-busy-wait`` PreToolUse hook handler (#1946).

The mechanical half of #1944's prose rule. #1944 rewrote the async dispatch
rules in ``auto-dev-{plan,impl,review}.md`` after finding a headless review
pass that spent 173 of its 234 ``Bash`` calls on ``true`` — a worker holding
its turn open waiting for an async subagent that no longer had a blocking
primitive to wait on. That pattern is worse than wasteful: ADR-0014 removed
every kill timer, so the only automated stuck-worker signal left is the
transcript-staleness liveness sweep, and a no-op poll loop keeps the
transcript fresh enough that the spinning worker classifies as LIVE and
``session.needs_attention`` never fires. The prose rule shipped in #1945;
this is the enforcement surface it cited.

Claude Code invokes this before every Bash tool call in a dispatched worker,
wired as the second command on the existing ``"Bash"`` PreToolUse matcher in
:func:`cw.spawn_hooks._build_hook_settings` (alongside ``cw guard-cwd``). It
reads the hook JSON from stdin and exits ``2`` (block) on four shapes:

1. a ``while``/``until`` loop that calls ``pgrep``/``pidof`` (#3029), in a
   foreground *or* backgrounded call: both match every process on the host,
   so another worktree's identical run keeps the loop alive, and ``pgrep -f``
   also matches the loop's own shell,
2. a bare ``true`` / ``:`` no-op,
3. a bare ``sleep N`` with no follow-on work,
4. the same command repeated ``repeat_threshold`` times inside a rolling
   ``window_seconds`` window.

Two sanctioned polls are exempt, and only from rule 4: a command that is
nothing but one ``gate_job.py run`` simple command (a gate job call, #4267),
and a command that is nothing but one ``cw review converge confirm-job``
simple command (a confirmation-job start or poll, #4268), whose 20-second
foreground polls repeat one command by design. Rules 2 and 3 also apply to
a gate job's ``--command`` string, and rule 1 sees it
through :func:`cw.cli._shell_scan.nested_scripts`.

Everything else is a best-effort no-op (exit ``0``): a backgrounded call that
is not such a loop, an unreadable stdin, a missing/malformed context, a
contended lock, a disabled guard, or any unexpected error. Mirrors
``cw guard-cwd``'s contract exactly — a guard that crashed or blocked
spuriously would wedge every Bash call in every worker, which is strictly worse
than not guarding.
"""

from __future__ import annotations

import hashlib
import re
import sys
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import NamedTuple

import click

from cw._hook_context import _read_cw_context, _write_cw_context_locked
from cw.cli._base import main
from cw.cli._hook_io import (
    _context_str,
    _extract_bash_command,
    _read_hook_stdin_json,
    find_lane_config,
)
from cw.cli._shell_scan import (
    MAX_NESTING,
    any_nested_script,
    basename,
    gate_job_command,
    gate_job_run_args,
    is_gate_job_token,
    line_segments,
)
from cw.config import load_orchestrator_config
from cw.events import record_event
from cw.models import OrchestratorEventType

# PreToolUse contract: exit 2 blocks the tool call and feeds stderr back to
# the agent; any other code (0 here) allows it. Same convention as
# cw guard-cwd's _GUARD_CWD_BLOCK_EXIT.
_GUARD_BUSY_WAIT_BLOCK_EXIT = 2

# cw-context.json state keys. Module-local rather than promoted into
# cw.models alongside AGENT_SPAWN_STAMP_KEY: nothing outside this module
# reads the block. The agent-spawn stamp earned its promotion because
# cw.reconcile._shared reads it from the other side; this guard has no such
# consumer, and inventing one would be speculative coupling.
_BUSY_WAIT_STATE_KEY = "busy_wait_guard"
_BUSY_WAIT_RECENT_COMMANDS_KEY = "recent_commands"
_BUSY_WAIT_COMMAND_HASH_KEY = "command_hash"
_BUSY_WAIT_TS_KEY = "ts"

# Hex chars of the sha256 digest kept (~64 bits). Collision probability is a
# non-concern at this scale — a handful of distinct commands per worker,
# pruned every window_seconds — and the short form keeps cw-context.json
# readable when an operator opens it to diagnose a false positive.
_BUSY_WAIT_HASH_PREFIX_LEN = 16

# Hard cap on retained entries, independent of the time window: a worker
# issuing hundreds of distinct commands inside one window must not grow the
# context file without bound.
_BUSY_WAIT_HISTORY_MAXLEN = 20

# Anchored at both ends. `true` and `:` are the shell's canonical no-ops;
# anything appended to them (`true && ./build.sh`) is real work.
_BARE_NOOP_RE = re.compile(r"^(true|:)\s*$")
# End-anchored so `sleep 5 && ./run_tests.sh` falls through — a sleep that
# precedes real work is a delay, not a busy-wait.
_BARE_SLEEP_RE = re.compile(r"^sleep\s+[0-9]+(\.[0-9]+)?[smhd]?\s*$")

_REASON_BARE_NOOP = "bare_noop"
_REASON_BARE_SLEEP = "bare_sleep"
_REASON_REPEAT_THRESHOLD = "repeat_threshold"
_REASON_PROCESS_SCAN_WAIT = "process_scan_wait"

_REASON_LABELS = {
    _REASON_BARE_NOOP: "bare `true`/`:` no-op",
    _REASON_BARE_SLEEP: "bare `sleep` with no follow-on work",
    _REASON_REPEAT_THRESHOLD: "identical command repeated inside the window",
    _REASON_PROCESS_SCAN_WAIT: "`pgrep`/`pidof` inside a `while`/`until` loop",
}

# #3029: a wait loop on a host-wide process scan. `while`/`until` open a wait
# frame, `for`/`select` a non-wait one, and `done` closes the innermost.
_WAIT_LOOPS = frozenset({"while", "until"})
_OTHER_LOOPS = frozenset({"for", "select"})
# Shell keywords that can precede a command word without being one.
_LEADING_KEYWORDS = frozenset({"!", "{", "do", "then", "else", "elif", "time"})
_PROCESS_SCAN_TOOLS = frozenset({"pgrep", "pidof"})
# `$(pgrep ...)` / backtick forms the tokeniser leaves inside a quoted word.
_PROCESS_SCAN_SUBSTITUTION_RE = re.compile(r"(\$\(|`)\s*([^\s()`]*/)?(pgrep|pidof)\b")
# Cheap text prefilters before tokenising for a gate job call (#4267).
_GATE_JOB_SCRIPT_TEXT = "gate_job.py"
_GATE_JOB_VARIABLE_TEXT = "GATE_JOB"


class _GuardSettings(NamedTuple):
    """The three knobs resolved for one hook invocation."""

    enabled: bool
    repeat_threshold: int
    window_seconds: int


class _BlockDecision(NamedTuple):
    """A decided block, carrying everything both records need."""

    reason: str
    command_hash: str
    client: str | None
    lane: str | None
    session_id: str | None
    repeat_threshold: int | None = None
    window_seconds: int | None = None


def _warn_unexpected_shape(detail: str) -> None:
    """Emit the single loud fail-open warning line #1946 R1 requires.

    This command is wired ONLY to the ``"Bash"`` PreToolUse matcher, so
    ``tool_input.command`` being absent or the wrong type is always
    anomalous, never routine — unlike an unreadable stdin, which is a
    pre-existing, silent, genuinely routine fail-open case shared with every
    other hook. No captured Bash-tool payload exists in this repo (only the
    Agent-tool shape, in ``tests/test_cli_agent_spawn_stamp.py``), so these
    field names are inferred. A wrong inference must degrade to "guard does
    not fire, and says so on every call it does not fire for" rather than
    "guard silently never fires and no fixture can catch it" (#1646's own
    warning about exactly this failure mode).
    """
    click.echo(
        f"WARN (cw guard-busy-wait, #1946): unexpected Bash PreToolUse "
        f"payload shape -- {detail}. Failing open (this call was NOT "
        "classified); the tool_input field-name inference in "
        "guard_busy_wait.py may need updating against a real payload.",
        err=True,
    )


def _hash_command(command: str) -> str:
    """Return a stable, truncated hash of the whitespace-normalized command.

    #1946 R7: shell commands routinely embed secrets inline (Authorization
    headers, exported API keys), and ``cw-context.json``'s only prior write
    precedent is a plain integer counter — this must not be the first time
    it holds attacker-useful content. Repeat detection needs equality, not
    the text itself.

    Normalization collapses runs of whitespace so ``git  status`` and
    ``git status`` count as the same command: an agent re-issuing a poll
    with incidental spacing changes is still busy-waiting.
    """
    normalized = " ".join(command.split())
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return digest[:_BUSY_WAIT_HASH_PREFIX_LEN]


def _resolve_settings(client: str | None, lane: str | None) -> _GuardSettings:
    """Resolve the guard's three knobs for *client*/*lane*.

    Precedence, mirroring :func:`cw.reconcile._shared.resolve_reap_policy`:
    a non-None lane-level override wins, else the global default. A client
    absent from ``clients.yaml``, or a lane name not declared for it, falls
    through to the global config — which is also the pre-#1946 behaviour for
    any context written before the ``lane`` key existed.

    Reloaded from disk on every invocation (each hook call is its own
    subprocess), so an operator's edit takes effect on the next Bash call
    with no worker restart.

    The lane lookup is the shared :func:`cw.cli._hook_io.find_lane_config`.
    The toggle is not routed through
    :func:`~cw.cli._hook_io.resolve_guard_enabled` like the other guards':
    it resolves alongside two numeric knobs from the same lane, in one read.
    """
    global_cfg = load_orchestrator_config()
    enabled = global_cfg.busy_wait_guard_enabled
    repeat_threshold = global_cfg.busy_wait_guard_repeat_threshold
    window_seconds = global_cfg.busy_wait_guard_window_seconds

    lane_cfg = find_lane_config(client, lane)
    if lane_cfg is not None:
        if lane_cfg.busy_wait_guard_enabled is not None:
            enabled = lane_cfg.busy_wait_guard_enabled
        if lane_cfg.busy_wait_guard_repeat_threshold is not None:
            repeat_threshold = lane_cfg.busy_wait_guard_repeat_threshold
        if lane_cfg.busy_wait_guard_window_seconds is not None:
            window_seconds = lane_cfg.busy_wait_guard_window_seconds

    return _GuardSettings(enabled, repeat_threshold, window_seconds)


def _entry_within(entry: object, cutoff: datetime) -> bool:
    """Return True iff *entry* is a well-formed record newer than *cutoff*."""
    if not isinstance(entry, dict):
        return False
    raw_ts = entry.get(_BUSY_WAIT_TS_KEY)
    if not isinstance(raw_ts, str):
        return False
    try:
        stamped = datetime.fromisoformat(raw_ts)
    except ValueError:
        return False
    if stamped.tzinfo is None:
        stamped = stamped.replace(tzinfo=UTC)
    return stamped >= cutoff


def _repeat_threshold_tripped(
    cwd_value: str, command_hash: str, settings: _GuardSettings
) -> bool:
    """Append this call to the rolling window; return whether it trips.

    The read-prune-count-append runs inside
    :func:`cw._hook_context._write_cw_context_locked`, the shared locked
    read-modify-write primitive ``cw agent-spawn-pre`` and ``cw signal-stop``
    already use against the same file — this guard is its third consumer,
    exactly the case its docstring anticipates.

    That primitive's return value answers "did a write happen", not "should
    this call block", so the block decision rides out on a closure-captured
    cell instead. A lock exhaustion, a missing context file, or any parse
    error leaves the cell False — the fail-open outcome — because the
    primitive never calls the mutation at all in those cases.

    On a trip the offending call is deliberately NOT appended: the block
    already ends the call, and recording it would push the window one entry
    further with every retry, so a worker that ignored one block would need
    a fresh N repeats to trip again.
    """
    tripped = [False]
    now = datetime.now(UTC)
    cutoff = now - timedelta(seconds=settings.window_seconds)

    def _mutate(context: dict[str, object]) -> dict[str, object]:
        block = context.get(_BUSY_WAIT_STATE_KEY)
        raw_entries = (
            block.get(_BUSY_WAIT_RECENT_COMMANDS_KEY, [])
            if isinstance(block, dict)
            else []
        )
        entries = raw_entries if isinstance(raw_entries, list) else []
        surviving = [entry for entry in entries if _entry_within(entry, cutoff)]
        matching = sum(
            1
            for entry in surviving
            if entry.get(_BUSY_WAIT_COMMAND_HASH_KEY) == command_hash
        )
        if matching >= settings.repeat_threshold - 1:
            tripped[0] = True
        else:
            surviving.append(
                {
                    _BUSY_WAIT_COMMAND_HASH_KEY: command_hash,
                    _BUSY_WAIT_TS_KEY: now.isoformat(),
                }
            )
        context[_BUSY_WAIT_STATE_KEY] = {
            _BUSY_WAIT_RECENT_COMMANDS_KEY: surviving[-_BUSY_WAIT_HISTORY_MAXLEN:]
        }
        return context

    _write_cw_context_locked(cwd_value, _mutate)
    return tripped[0]


def _leading_word(segment: list[str]) -> str:
    """The command word of *segment*, past ``!``/``do``/``then``-style keywords."""
    return next((token for token in segment if token not in _LEADING_KEYWORDS), "")


def _update_loop_stack(stack: list[bool], segment: list[str]) -> None:
    """Open or close a loop frame for *segment* (True marks a wait loop)."""
    word = _leading_word(segment)
    if word in _WAIT_LOOPS:
        stack.append(True)
    elif word in _OTHER_LOOPS:
        stack.append(False)
    elif word == "done" and stack:
        stack.pop()


def _segment_scans_processes(segment: list[str]) -> bool:
    """Whether a token of *segment* is ``pgrep``/``pidof`` or substitutes one."""
    return any(
        basename(token) in _PROCESS_SCAN_TOOLS
        or _PROCESS_SCAN_SUBSTITUTION_RE.search(token) is not None
        for token in segment
    )


def _scan_script(command: str, *, inside_loop: bool, depth: int) -> bool:
    """Whether *command* calls ``pgrep``/``pidof`` while a wait loop is open.

    Loop state lives here rather than in :func:`cw.cli._shell_scan.command_matches`
    because the verdict on a segment depends on the segments before it. The stack
    is updated *before* a segment is scanned so the ``pgrep`` inside an
    ``until`` header counts. A script handed to ``bash -c``/``eval`` inherits the
    waiting state of the segment that carries it. Raises ``ValueError`` on an
    unparseable *command*; an unparseable nested script ends the nested scan of
    its segment.
    """
    stack: list[bool] = []
    for segment in line_segments(command):
        _update_loop_stack(stack, segment)
        waiting = inside_loop or any(stack)
        if waiting and _segment_scans_processes(segment):
            return True
        if depth < MAX_NESTING and any_nested_script(
            segment,
            partial(_scan_script, inside_loop=waiting, depth=depth + 1),
        ):
            return True
    return False


def _waits_on_process_scan(command: str) -> bool:
    """True when *command* waits in a ``while``/``until`` loop on ``pgrep``/``pidof``
    (#3029). Best-effort: an unparseable command gives no verdict (False)."""
    if not any(name in command for name in _PROCESS_SCAN_TOOLS):
        return False
    try:
        return _scan_script(command, inside_loop=False, depth=0)
    except ValueError:
        return False


def _bare_reason(stripped: str) -> str | None:
    """The bare no-op or bare sleep reason *stripped* matches, else None."""
    if _BARE_NOOP_RE.match(stripped):
        return _REASON_BARE_NOOP
    if _BARE_SLEEP_RE.match(stripped):
        return _REASON_BARE_SLEEP
    return None


def _gate_job_inner_bare_reason(command: str) -> str | None:
    """The bare rule a gate job's ``--command`` string trips (#4267).

    Without it the repeat-rule exemption for gate job polls would let a worker
    busy-wait through a job whose command is ``sleep 300`` or ``true``. Best
    effort: an unparseable command gives no verdict here.
    """
    if _GATE_JOB_SCRIPT_TEXT not in command and _GATE_JOB_VARIABLE_TEXT not in command:
        return None
    try:
        segments = line_segments(command)
    except ValueError:
        return None
    for segment in segments:
        for index, token in enumerate(segment):
            if not is_gate_job_token(token):
                continue
            inner = gate_job_command(segment[index + 1 :])
            reason = None if inner is None else _bare_reason(inner.strip())
            if reason is not None:
                return reason
    return None


def _is_single_gate_job_run(command: str) -> bool:
    """Whether *command* is exactly one ``gate_job.py run`` simple command."""
    try:
        segments = line_segments(command)
    except ValueError:
        return False
    return len(segments) == 1 and gate_job_run_args(segments[0]) is not None


_CONFIRM_JOB_PREFIX = ("cw", "review", "converge", "confirm-job")


def _is_single_confirm_job(command: str) -> bool:
    """Whether *command* is exactly one ``cw review converge confirm-job`` call."""
    try:
        segments = line_segments(command)
    except ValueError:
        return False
    return (
        len(segments) == 1
        and tuple(segments[0][: len(_CONFIRM_JOB_PREFIX)]) == _CONFIRM_JOB_PREFIX
    )


def _classify_command(
    cwd_value: str,
    command: str,
    context: dict[str, object],
    settings: _GuardSettings,
    *,
    run_in_background: bool,
) -> _BlockDecision | None:
    """Apply the rejection rules in order; first match wins.

    The process-scan rule (#3029) runs first and applies to a backgrounded
    call too: a backgrounded shell that loops on ``pgrep`` is the one that
    strands. A backgrounded call otherwise returns immediately and cannot hold
    the turn open, so it is allowed past this point.

    Order matters: the stateless shapes are checked before the repeat-window
    rule so a bare no-op trips on its very first call (the incident shape)
    rather than after N repeats, and so a blocked call never consumes a slot in
    the rolling window.
    """
    stripped = command.strip()
    command_hash = _hash_command(command)

    def _decision(
        reason: str,
        *,
        repeat_threshold: int | None = None,
        window_seconds: int | None = None,
    ) -> _BlockDecision:
        return _BlockDecision(
            reason=reason,
            command_hash=command_hash,
            client=_context_str(context, "client"),
            lane=_context_str(context, "lane"),
            session_id=_context_str(context, "session_id"),
            repeat_threshold=repeat_threshold,
            window_seconds=window_seconds,
        )

    if _waits_on_process_scan(command):
        return _decision(_REASON_PROCESS_SCAN_WAIT)
    if run_in_background:
        return None
    bare_reason = _bare_reason(stripped) or _gate_job_inner_bare_reason(command)
    if bare_reason is not None:
        return _decision(bare_reason)
    # #4267: polling a gate job repeats one command by design, so a call that
    # is nothing but one ``gate_job.py run`` segment skips the repeat rule only.
    # #4268: a lone confirm-job start or poll is the same shape.
    if _is_single_gate_job_run(command) or _is_single_confirm_job(command):
        return None
    if _repeat_threshold_tripped(cwd_value, command_hash, settings):
        return _decision(
            _REASON_REPEAT_THRESHOLD,
            repeat_threshold=settings.repeat_threshold,
            window_seconds=settings.window_seconds,
        )
    return None


def _is_settled_background_call(payload: dict[str, object]) -> bool:
    """True for a well-formed backgrounded Bash call: ``tool_input`` a dict,
    ``run_in_background`` exactly ``True`` and ``command`` a ``str`` (#2229).

    Side-effect free, unlike :func:`~cw.cli._hook_io._extract_bash_command`,
    so it can run before the enabled gate without emitting shape warnings
    from a disabled guard. For a well-formed backgrounded call that is not a
    process-scan wait loop (#3029) the extractor returns ``(command, True)``
    with no warning and :func:`_classify` returns None whether or not the guard
    is enabled -- so the config reads it would trigger are pure cost. Only for
    that shape: a backgrounded wait loop on ``pgrep`` is refused when enabled.
    """
    tool_input = payload.get("tool_input")
    if not (
        isinstance(tool_input, dict) and tool_input.get("run_in_background") is True
    ):
        return False
    command = tool_input.get("command")
    return isinstance(command, str) and not _waits_on_process_scan(command)


def _classify() -> _BlockDecision | None:
    """Return the block decision for this hook invocation, or None to allow."""
    payload = _read_hook_stdin_json()
    if payload is None:
        return None
    cwd_value = payload.get("cwd")
    if not isinstance(cwd_value, str) or not cwd_value:
        return None
    # #2229: a settled backgrounded call is allowed regardless of the guard's
    # settings, so return before resolving them (see the predicate's docstring).
    if _is_settled_background_call(payload):
        return None

    context = _read_cw_context(cwd_value) or {}
    settings = _resolve_settings(
        _context_str(context, "client"), _context_str(context, "lane")
    )
    # Gate before touching state: a disabled guard must leave no trace in
    # cw-context.json at all, not merely decline to block.
    if not settings.enabled:
        return None

    command, run_in_background = _extract_bash_command(payload, _warn_unexpected_shape)
    # An unclassifiable payload (already warned about) allows. A backgrounded
    # call is allowed too, except a process-scan wait loop (#3029), which
    # _classify_command refuses before it reaches the no-op rules.
    if command is None:
        return None

    return _classify_command(
        cwd_value, command, context, settings, run_in_background=run_in_background
    )


def _threshold_text(decision: _BlockDecision) -> str:
    """Render the tripped threshold, or ``n/a`` for the stateless reasons."""
    if decision.repeat_threshold is None or decision.window_seconds is None:
        return "n/a"
    return f"{decision.repeat_threshold}/{decision.window_seconds}s"


_NOTIFICATION_GUIDANCE = (
    "Never busy-wait: end the turn; the completion notification resumes "
    "you (see the async dispatch note in auto-dev-{plan,impl,review}.md, "
    "#1944).\n"
)
_PROCESS_SCAN_GUIDANCE = (
    "A `pgrep`/`pidof` wait loop matches other worktrees' processes, and "
    "`pgrep -f` also matches this call's own shell, so it may never exit "
    "(#3029). Do not retry another spelling such as `ps | grep`. Run a "
    "quality gate or a `git push` as a gate job (rule 8), and any other "
    "command in the foreground; to wait on something you started, wait on "
    "its own pid or exit-code file. If you only mention these words in a "
    "heredoc, write the file with the Write tool.\n"
)


def _block_message(decision: _BlockDecision) -> str:
    """Build the stderr record the blocked agent reads back (#1946 R8)."""
    label = _REASON_LABELS.get(decision.reason, decision.reason)
    guidance = (
        _PROCESS_SCAN_GUIDANCE
        if decision.reason == _REASON_PROCESS_SCAN_WAIT
        else _NOTIFICATION_GUIDANCE
    )
    return (
        f"BLOCKED (#1946): cw guard-busy-wait rejected — {label} "
        f"(command_hash={decision.command_hash}, "
        f"threshold={_threshold_text(decision)}).\n"
        f"{guidance}"
        "False positive? Disable via busy_wait_guard_enabled: false (per-lane "
        "or global) in orchestrator.yaml — see CONFIG_REFERENCE.md."
    )


def _record_block(decision: _BlockDecision) -> None:
    """Append the durable bus record for a block; never raise.

    Deliberately isolated in its own try/except rather than folded into
    :func:`guard_busy_wait`'s outer fail-open wrapper. Once classification
    has decided to block, a failure to *record* that block (event-bus I/O
    error, contention on the inbox) must never suppress the block itself —
    collapsing the two would silently convert "the event bus is briefly
    unwritable" into "guard-busy-wait allows a busy-wait through", the exact
    inversion of why this record exists.
    """
    try:
        record_event(
            OrchestratorEventType.GUARD_BUSY_WAIT_BLOCKED,
            {
                "client": decision.client,
                "lane": decision.lane,
                "reason": decision.reason,
                "command_hash": decision.command_hash,
                "repeat_threshold": decision.repeat_threshold,
                "window_seconds": decision.window_seconds,
            },
            correlation_id=decision.session_id,
        )
    except Exception:  # noqa: BLE001 — a failed record must not undo a block.
        return


@main.command(name="guard-busy-wait")
def guard_busy_wait() -> None:
    """Block a Bash tool call that is busy-waiting rather than doing work.

    Reads the PreToolUse hook JSON from stdin and consults
    ``<cwd>/.claude/cw-context.json`` for the client/lane whose config gates
    the guard. Exits 2 (block) on a confirmed busy-wait shape; exits 0
    (no-op) on everything else, including any unexpected error — the hook
    must never crash. See module docstring.
    """
    try:
        decision = _classify()
    except Exception:  # noqa: BLE001 — a hook must never crash; fail open.
        return
    if decision is None:
        return
    _record_block(decision)
    click.echo(_block_message(decision), err=True)
    sys.exit(_GUARD_BUSY_WAIT_BLOCK_EXIT)
