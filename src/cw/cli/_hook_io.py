"""Shared stdin/file JSON helpers for Claude Code hook handlers (#940).

Both the Stop hook (``cw signal-stop``, ``cli/stop_hook/``) and the
PreToolUse guard (``cw guard-cwd``, ``cli/guard.py``) read a JSON hook
payload from stdin, and both may then load ``.claude/cw-context.json`` from
a ``cwd`` the payload names. Extracted here so a fix to either read path
(a new stdin/JSON edge case, a cw-context.json shape change) can't drift
between the two — previously each hook reimplemented this independently.

The context file's own locked read/write primitives (``_read_cw_context``,
``_context_lock``, ``_write_cw_context_locked``, #1947) lived here until
#2458 moved them down to :mod:`cw._hook_context`, so ``cw.result`` can share
them without importing upward into ``cw.cli``.

``_context_str`` (#2211) is here for the same reason one level down: the
readers return ``dict[str, object]``, so every guard that pulls a scalar
(``client``, ``lane``, ``session_id``) out of a context needs the identical
narrowing. ``cw guard-busy-wait`` and ``cw agent-spawn-pre`` had independently
grown byte-identical copies of it before this module took ownership.

``active_headless_context``/``enforce`` (#2303) followed once a second
PreToolUse guard (``cw background-tool-guard-pre``) needed the same
"headless workers only" scoping and exit-code contract ``cw agent-spawn-pre``
already had, and ``_extract_bash_command`` came with them from
``cw guard-busy-wait`` — taking a ``warn`` callback so each guard's fail-open
warning keeps its own attribution.

``resolve_guard_enabled``/``find_lane_config`` (#2303 round 2) are the kill
switch every default-on PreToolUse guard shares: a global default in
``orchestrator.yaml`` with a bidirectional per-lane override in
``clients.yaml``. ``cw agent-spawn-pre`` and ``cw background-tool-guard-pre``
had grown structurally identical resolvers against two field names, and
``cw guard-busy-wait`` a third copy of the same lane scan inside its
three-knob ``_resolve_settings``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple

import click

from cw._hook_context import _read_cw_context
from cw.cli._shell_scan import command_matches
from cw.config import load_clients, load_orchestrator_config
from cw.models import BASH_TOOL_NAME, HOOK_CONTEXT_RELATIVE_PATH
from cw.models.client import CLIENT_CONTEXT_KEY

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.models import LaneConfig

# The default-on guard toggles resolved by resolve_guard_enabled. Each names a
# field declared on BOTH OrchestratorConfig (the global default) and
# LaneConfig (the ``None``-means-inherit lane override); the Literal keeps a
# misspelt toggle a type error rather than an AttributeError inside a hook
# that fails open and so would never surface it.
GuardToggle = Literal["subagent_spawn_guard_enabled", "background_tool_guard_enabled"]

# PreToolUse contract: exit 2 blocks the tool call and feeds stderr back to
# the agent. Same convention as cw guard-cwd and cw guard-busy-wait.
_PRETOOLUSE_BLOCK_EXIT = 2


def _read_hook_stdin_json() -> dict[str, object] | None:
    """Return the parsed JSON object from stdin, or None on any failure.

    Best-effort: unreadable stdin, an empty body, malformed JSON, or a
    non-object payload all yield None (silent no-op) — a hook must never
    crash or block the tool call it's wrapping.
    """
    try:
        stdin_text = sys.stdin.read()
    except (OSError, ValueError):
        return None
    if not stdin_text:
        return None
    try:
        payload = json.loads(stdin_text)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _context_str(context: dict[str, object], key: str) -> str | None:
    """Return ``context[key]`` when it is a non-empty string, else None.

    The context readers hand back ``dict[str, object]`` because the file is
    only known to be a JSON object, so every guard that wants a scalar out of
    it — ``client``, ``lane``, ``session_id`` — needs the same
    isinstance-and-non-empty narrowing. Collapsing the empty string to None
    matters: an empty ``client`` must not resolve a lane override, and it is
    the shape a partially-written context actually produces.
    """
    value = context.get(key)
    return value if isinstance(value, str) and value else None


def find_cw_context(start: Path) -> dict[str, object] | None:
    """Search *start* and its parents for a ``.claude/cw-context.json`` (#2210).

    The hooks are handed an exact worktree root by Claude Code, so
    :func:`cw._hook_context._read_cw_context` looks in one place. An
    operator-run CLI command is not: it may be invoked from anywhere inside
    the tree, so it needs the upward walk
    ``.claude/scripts/check_not_main_checkout.py`` already does. This
    delegates the actual read to :func:`_read_cw_context` rather than parsing
    the file a second way — one parser, two search strategies — and
    joins the shared :data:`~cw.models.HOOK_CONTEXT_RELATIVE_PATH` rather than
    re-spelling the path, so this discovery and #2226's guard cannot drift
    onto two different files later.

    Returns the NEAREST context, or None when no ancestor has one. Same
    fail-open contract as every other cw context guard: a missing, unreadable
    or malformed file is indistinguishable from "not a dispatch worker", which
    is the safe direction for a guard that refuses work.
    """
    resolved = start.resolve()
    for candidate in [resolved, *resolved.parents]:
        if (candidate / HOOK_CONTEXT_RELATIVE_PATH).is_file():
            return _read_cw_context(str(candidate))
    return None


def find_cw_context_failopen(start: Path) -> dict[str, object] | None:
    """:func:`find_cw_context`, but a non-UTF-8 context file reads as absent (#2651).

    :func:`cw._hook_context._read_cw_context` catches only ``OSError`` and
    ``json.JSONDecodeError``, so a context file that is not UTF-8 raises
    ``UnicodeDecodeError`` out of the walk. An operator-run CLI that derives
    identity from the context must not crash on it, so this guard maps it to
    None.
    """
    try:
        return find_cw_context(start)
    except UnicodeDecodeError:
        return None


class ContextIdentity(NamedTuple):
    """The nearest cw-context's non-empty string identity keys (None when absent)."""

    session_id: str | None
    ticket_id: str | None
    client: str | None


_NO_CONTEXT_IDENTITY = ContextIdentity(session_id=None, ticket_id=None, client=None)


def context_identity(start: Path) -> ContextIdentity:
    """The nearest cw-context's ``session_id``, ``ticket_id`` and ``client``.

    (#2651, #3312, #3986.) One fail-open walk (:func:`find_cw_context_failopen`)
    reads all three keys, each a non-empty string or None. No context reads as
    all None.
    """
    context = find_cw_context_failopen(start)
    if context is None:
        return _NO_CONTEXT_IDENTITY
    return ContextIdentity(
        session_id=_context_str(context, "session_id"),
        ticket_id=_context_str(context, "ticket_id"),
        client=_context_str(context, CLIENT_CONTEXT_KEY),
    )


def active_headless_context(payload: dict[str, object]) -> dict[str, object] | None:
    """Return the cw context iff this spawn is inside a headless worker.

    Scoped deliberately: an operator's interactive session may fork a
    subagent for whatever they like, and a caller outside any cw worktree
    (``orchestrate-phase.md``, a detached gate worktree) is structurally
    exempt because no ancestor carries a context file.

    Uses the upward-walking :func:`~cw.cli._hook_io.find_cw_context` rather
    than an exact-path read so a worker whose cwd has moved into a
    subdirectory is still covered — the same reason #2210 introduced it.
    """
    cwd_value = payload.get("cwd")
    if not isinstance(cwd_value, str) or not cwd_value:
        return None
    context = find_cw_context(Path(cwd_value))
    if context is None:
        return None
    return context if context.get("headless") is True else None


def enforce(reason: str | None) -> None:
    """Apply *reason* to the PreToolUse exit-code contract.

    Exits 2 when there is a reason — the spawn never runs, and the agent reads
    the reason back from stderr, which is how it learns what to retry with.
    Does nothing at all for None.
    """
    if reason is None:
        return
    click.echo(reason, err=True)
    sys.exit(_PRETOOLUSE_BLOCK_EXIT)


def _extract_bash_command(
    payload: dict[str, object], warn: Callable[[str], None]
) -> tuple[str | None, bool]:
    """Return ``(command, run_in_background)`` from a Bash PreToolUse payload.

    Defensive by design: every read is ``.get()``-based and type-checked, and
    a missing or wrong-type ``command`` is the routine "cannot classify this
    call, allow it" case, never a crash. Every anomalous shape is reported
    through *warn*, the calling guard's own attributed fail-open warning.
    """
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        warn(f"tool_input is {type(tool_input).__name__}, expected dict")
        return None, False
    run_in_background_raw = tool_input.get("run_in_background", False)
    if isinstance(run_in_background_raw, bool):
        run_in_background = run_in_background_raw
    else:
        warn(
            f"tool_input.run_in_background is "
            f"{type(run_in_background_raw).__name__}, expected bool"
        )
        run_in_background = False
    command = tool_input.get("command")
    if not isinstance(command, str):
        warn(f"tool_input.command is {type(command).__name__}, expected str")
        return None, run_in_background
    return command, run_in_background


def _ignore_warning(_detail: str) -> None:
    """A malformed Bash payload is simply not refused; nothing to report."""


def classify_headless_bash(
    payload: dict[str, object] | None,
    segment_predicate: Callable[[list[str]], bool],
    reason: str,
) -> str | None:
    """*reason* when *segment_predicate* refuses a headless worker's Bash call.

    The shared verdict body of the Bash PreToolUse guards (#4062 extracted it
    from ``guard_git_stash`` and ``guard_hook_install``). Total over the
    payload's shape: a missing payload, another tool, a non-dict ``tool_input``,
    a non-string or missing ``command`` and an unparseable command (unterminated
    quote) all give no verdict. It does not guard the context-file read inside
    :func:`active_headless_context`.
    """
    if payload is None or payload.get("tool_name") != BASH_TOOL_NAME:
        return None
    if active_headless_context(payload) is None:
        return None
    command, _run_in_background = _extract_bash_command(payload, _ignore_warning)
    if command is None:
        return None
    try:
        refused = command_matches(command, segment_predicate)
    except ValueError:
        return None
    return reason if refused else None


def find_lane_config(client: str | None, lane: str | None) -> LaneConfig | None:
    """Return *client*'s declared *lane* from ``clients.yaml``, or None.

    None when either name is missing or empty, the client is not in
    ``clients.yaml``, or it declares no lane of that name — every one of which
    means "no lane override", so a caller falls through to the global default.
    Reloaded from disk on every call: each hook invocation is its own
    subprocess, so an operator's edit takes effect on the next tool call.
    """
    if not client or not lane:
        return None
    client_cfg = load_clients().get(client)
    if client_cfg is None:
        return None
    for lane_cfg in client_cfg.effective_lanes:
        if lane_cfg.name == lane:
            return lane_cfg
    return None


def resolve_guard_enabled(
    client: str | None, lane: str | None, toggle: GuardToggle
) -> bool:
    """Resolve a default-on guard's kill switch for *client*/*lane*.

    A non-None lane-level override wins in either direction, else the global
    default in ``orchestrator.yaml`` — the precedence
    :func:`cw.cli.guard_busy_wait._resolve_settings` established (#1946). A
    client absent from ``clients.yaml``, or a lane it does not declare, falls
    through to the global value. Re-read from disk on every invocation, so the
    kill switch needs no worker restart — the point of having one on a guard
    that can refuse work.
    """
    enabled: bool = getattr(load_orchestrator_config(), toggle)
    lane_cfg = find_lane_config(client, lane)
    if lane_cfg is None:
        return enabled
    override: bool | None = getattr(lane_cfg, toggle)
    return enabled if override is None else override
