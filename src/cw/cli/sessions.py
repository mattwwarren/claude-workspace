"""Session inspection commands: ``list``/``status``/``guide``/``peek``.

Also holds ``completion``. The ``signal-stop`` backstop lives in
:mod:`cw.cli.stop_hook`.
"""

from __future__ import annotations

import importlib.resources
import json
from collections import deque

import click

from cw._state_backup import preview_retirement
from cw._util import _iter_assistant_text_blocks, claude_project_dir
from cw.cli._base import (
    _complete_session,
    _relative_time,
    handle_errors,
    main,
)
from cw.cli._freshness import (
    _emit_freshness_subline,
    _is_freshness_failure_detail,
)
from cw.config import load_clients, load_state, save_state, sessions_lock, state_file
from cw.exceptions import CwError
from cw.models import (
    DispatchSkipReason,
    SessionStatus,
)
from cw.orchestrate import latest_tick_summary_by_client


@main.command(name="migrate-sessions")
@click.option(
    "--confirm",
    metavar="DIGEST",
    help="Apply only the exact file reviewed in the preview.",
)
@handle_errors
def migrate_sessions(confirm: str | None) -> None:
    """Preview or confirm retirement of legacy interactive sessions.

    Drain the queue and stop writers first. Without --confirm this only
    prints affected IDs and the digest of the file being reviewed.
    """
    if confirm is None:
        plan = preview_retirement(state_file())
        if plan is None:
            click.echo("No legacy interactive sessions to retire.")
            return
        click.echo(
            json.dumps(
                {
                    "session_ids": plan.dropped,
                    "count": len(plan.dropped),
                    "digest": plan.digest,
                }
            )
        )
        return
    with sessions_lock():
        plan = preview_retirement(state_file())
        if plan is None or plan.digest != confirm:
            msg = "State changed or digest invalid. Run cw migrate-sessions again."
            raise CwError(msg)
        save_state(load_state(), retirement_confirmation=confirm)
    click.echo(f"Retired {len(plan.dropped)} sessions. Backup and audit saved.")


@main.command(name="list")
@handle_errors
def list_sessions() -> None:
    """List all sessions across clients.

    Read-only: never reconciles, takes no sessions lock and runs no ``gh`` or
    ``git``. A dead session shows as recorded until the next dispatch tick,
    ``cw doctor --reap``. For scripts use
    ``cw session list --json``.
    """
    _display_sessions()


@main.command()
@handle_errors
def status() -> None:
    """Show status dashboard across all clients.

    Read-only: never reconciles, takes no sessions lock and runs no ``gh`` or
    ``git``. Shows sessions as recorded, plus the last dispatch tick's
    freshness gates. A dead session stays listed until the next dispatch tick,
    ``cw doctor --reap``. For scripts use
    ``cw session list --json``.
    """
    _display_status()


@main.command(name="guide")
def guide() -> None:
    """Print the cw operator guide (how to drive a sprint with cw)."""
    text = (
        importlib.resources.files("cw")
        .joinpath("data/GUIDE.md")
        .read_text(encoding="utf-8")
    )
    click.echo(text)


def _display_sessions() -> None:
    """Display all tracked sessions. Read-only: never reconciles (#2938)."""
    state = load_state()

    if not state.sessions:
        click.echo("No sessions tracked.")
        return

    click.echo(f"{'CLIENT':<18} {'PURPOSE':<10} {'STATUS':<14} {'ID':<10} {'SINCE'}")
    click.echo("-" * 70)

    for s in state.sessions:
        if s.status == SessionStatus.COMPLETED:
            continue

        if s.status == SessionStatus.ACTIVE:
            since = _relative_time(s.resumed_at or s.started_at)
        elif s.status == SessionStatus.IDLE:
            since = _relative_time(s.idle_at or s.started_at)
        elif s.status == SessionStatus.BACKGROUNDED:
            since = _relative_time(s.backgrounded_at or s.started_at)
        else:
            since = _relative_time(s.started_at)

        click.echo(f"{s.client:<18} {s.purpose:<10} {s.status:<14} {s.id:<10} {since}")


def _display_status() -> None:
    """Show a summary dashboard across all clients.

    Read-only: never reconciles (#2938).
    """
    state = load_state()
    clients = load_clients()

    active = state.active_sessions()
    idled = state.idled_sessions()
    backgrounded = state.backgrounded_sessions()

    click.echo(f"Clients configured: {len(clients)}")
    click.echo(f"Active sessions:    {len(active)}")
    click.echo(f"Idle sessions:      {len(idled)}")
    click.echo(f"Backgrounded:       {len(backgrounded)}")
    click.echo()

    tick_data = latest_tick_summary_by_client()
    gated = {
        client_name: tick
        for client_name, tick in tick_data.items()
        if tick.skip_reason == DispatchSkipReason.FRESHNESS_GATE
    }
    freshness_warnings = {
        client_name: tick
        for client_name, tick in tick_data.items()
        if tick.skip_reason != DispatchSkipReason.FRESHNESS_GATE
        and _is_freshness_failure_detail(tick.freshness_detail)
    }
    if gated:
        click.echo("Freshness gates (action required):")
        for client_name, tick in gated.items():
            _emit_freshness_subline(
                client_name,
                tick.freshness_detail,
                tick.blocked_branch,
                tick.pending,
            )
    if freshness_warnings:
        click.echo("Freshness warnings (dispatch proceeded):")
        for client_name, tick in freshness_warnings.items():
            _emit_freshness_subline(
                client_name,
                tick.freshness_detail,
                tick.blocked_branch,
                tick.pending,
                is_blocked=False,
            )

    if active:
        click.echo("Active:")
        for s in active:
            since = _relative_time(s.resumed_at or s.started_at)
            click.echo(f"  {s.name} (since {since})")

    if idled:
        click.echo("Idle:")
        for s in idled:
            since = _relative_time(s.idle_at or s.started_at)
            click.echo(f"  {s.name} (since {since})")

    if backgrounded:
        click.echo("Backgrounded:")
        for s in backgrounded:
            click.echo(f"  {s.name}")


_COMPLETION_SCRIPTS = {
    "bash": 'eval "$(_CW_COMPLETE=bash_source cw)"',
    "zsh": 'eval "$(_CW_COMPLETE=zsh_source cw)"',
    "fish": "_CW_COMPLETE=fish_source cw | source",
}


@main.command()
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"]))
def completion(shell: str) -> None:
    """Output shell completion activation script.

    Add to your shell profile:

    \b
      # Bash (~/.bashrc)
      eval "$(_CW_COMPLETE=bash_source cw)"

    \b
      # Zsh (~/.zshrc)
      eval "$(_CW_COMPLETE=zsh_source cw)"

    \b
      # Fish (~/.config/fish/config.fish)
      _CW_COMPLETE=fish_source cw | source
    """
    # Output the activation one-liner for the user to add to their profile
    click.echo("# Add this to your shell profile:")
    click.echo(_COMPLETION_SCRIPTS[shell])


_PEEK_DEFAULT_LINES = 50
_PEEK_DEFAULT_SCROLLBACK = 200


def _peek_session(
    session_name: str,
    *,
    lines: int,
    scrollback: int,
) -> None:
    """Emit the last *lines* lines of worker output for *session_name*.

    Worker output is read from the session's Claude transcript
    (``~/.claude/projects/<encoded-cwd>/<claude_session_id>.jsonl``) rather
    than a multiplexer pane — dispatched workers run under the native daemon
    with no pane to scrape (see #504). Only assistant text blocks are
    surfaced; *scrollback* bounds how many trailing transcript output lines
    are considered before tailing the last *lines* of them. ``scrollback=0``
    means "no limit" — keep every output line.

    Raises :exc:`cw.exceptions.CwError` when the session is not found,
    is already completed, has no recorded Claude session id, or has no
    readable transcript.
    """
    state = load_state()
    session = state.find_by_name_or_id(session_name)
    if session is None:
        msg = f"Session '{session_name}' not found."
        raise CwError(msg)
    if session.status == SessionStatus.COMPLETED:
        msg = (
            f"Session '{session_name}' is completed (status: completed)."
            f" Run 'cw session result {session.id}' for its recorded result or"
            f" 'cw session show {session.id}' for its worktree and Claude"
            " session id."
        )
        raise CwError(msg)
    if session.claude_session_id is None:
        msg = f"Session '{session_name}' has no Claude session id recorded."
        raise CwError(msg)
    cwd = session.worktree_path or session.workspace_path
    transcript_path = claude_project_dir(cwd) / f"{session.claude_session_id}.jsonl"
    if not transcript_path.is_file():
        msg = (
            f"Transcript for session '{session_name}' not found at"
            f" {transcript_path}. Run 'cw session show {session.id}' for the"
            " session's worktree and Claude session id."
        )
        raise CwError(msg)
    # Bound peak memory to the scrollback window: a long-running session's
    # transcript can be many MB, but peek only ever shows the tail. The
    # deque drops older lines as it fills (maxlen=None keeps everything).
    window: deque[str] = deque(maxlen=scrollback or None)
    for text in _iter_assistant_text_blocks(transcript_path):
        window.extend(text.splitlines())
    content = "\n".join(list(window)[-lines:])
    if (
        len(window) < lines
        and content.strip()
        and not (scrollback and scrollback < lines)
    ):
        click.echo(
            f"Warning: fewer than {lines} lines available in transcript"
            f" (got {len(window)}).",
            err=True,
        )
    # Why: content is newline-joined with no trailing newline; click.echo
    # adds exactly one, matching terminal output convention (the old pane
    # path used nl=False because the adapter returned raw, newline-framed
    # scrollback).
    click.echo(content)


@main.command()
@click.argument("session_name", shell_complete=_complete_session)
@click.option(
    "--lines",
    "-n",
    default=_PEEK_DEFAULT_LINES,
    show_default=True,
    help="Number of lines to emit from the end of worker output.",
)
@click.option(
    "--scrollback",
    "-s",
    default=_PEEK_DEFAULT_SCROLLBACK,
    show_default=True,
    help="Max lines of transcript to scan. 0 = no limit (whole transcript).",
)
@handle_errors
def peek(session_name: str, lines: int, scrollback: int) -> None:
    """Emit the last N lines of worker output for a session."""
    _peek_session(session_name, lines=lines, scrollback=scrollback)
