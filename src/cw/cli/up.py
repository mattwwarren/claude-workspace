"""The ``cw up`` command: the dispatch loop and both channel servers."""

from __future__ import annotations

import click

from cw.cli._base import handle_errors, main
from cw.config import get_client
from cw.dispatch_supervisor import ServeOptions
from cw.up import run_up


# The options copy ``cw dev-queue serve``'s, minus --force and --supervised;
# tests/test_cli_up.py fails when the two drift.
@main.command(name="up")
@click.option(
    "--max-parallel",
    "-p",
    default=None,
    type=int,
    help="Override per-client concurrency cap.",
)
@click.option(
    "--use-plan",
    is_flag=True,
    default=False,
    help="Respect the persisted DispatchPlan ordering when claiming tasks.",
)
@click.option(
    "--parent",
    default=None,
    help=(
        "Orchestrator session ID. Spawned workers are linked back via "
        "parent_session_id + worker_session_ids."
    ),
)
@click.option(
    "--quiet",
    is_flag=True,
    default=False,
    help="Suppress per-tick operator output (for cron/scripted use).",
)
@click.option(
    "--auto-ff/--no-auto-ff",
    "auto_ff",
    default=True,
    help="Disable automatic fast-forward of local main (legacy block-only behavior).",
)
@click.option(
    "--client",
    "-c",
    default=None,
    help="Dispatch only this client's queue.",
)
@click.option(
    "--max-restarts",
    "max_restarts",
    type=int,
    default=-1,
    show_default=True,
    help="Maximum number of restarts. -1 = unlimited.",
)
@handle_errors
def up(
    max_parallel: int | None,
    use_plan: bool,
    parent: str | None,
    quiet: bool,
    auto_ff: bool,
    client: str | None,
    max_restarts: int,
) -> None:
    """Run the dispatch loop and both channel servers in the foreground.

    Starts ``cw dev-queue serve --supervised``, ``cw queue-channel serve`` and
    ``cw pr-channel serve`` together, prefixes each one's output with its name,
    and restarts a server that exits. It refuses to start if one of them is
    already running. Ctrl-C or SIGTERM stops everything.

    All three move onto newly installed code when the supervisor finds the
    dispatch loop stale (the checkout changed), when you send SIGHUP to
    ``cw up``, or when the dispatch loop exits 75 by itself (the installed
    version changed).

    The channel servers use their default addresses. See the dispatch runbook.
    """
    if client is not None:
        get_client(client)
    run_up(
        ServeOptions(
            max_parallel=max_parallel,
            use_plan=use_plan,
            parent=parent,
            quiet=quiet,
            auto_ff=auto_ff,
            client=client,
            max_restarts=max_restarts,
        )
    )
