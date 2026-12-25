"""``cw board``: the lane x stage pipeline cockpit."""

from __future__ import annotations

import click

from cw.board import run_board
from cw.cli._base import _complete_client, handle_errors, main


@main.command(name="board")
@click.option(
    "--once",
    is_flag=True,
    default=False,
    help="Print one frame and exit (for non-TTY/CI).",
)
@click.option(
    "--interval",
    type=int,
    default=5,
    show_default=True,
    help="Seconds between data refreshes (1-60).",
)
@click.option(
    "--client",
    "-c",
    "client_filter",
    default=None,
    shell_complete=_complete_client,
    help="Only render this client.",
)
@click.option(
    "--raw-events",
    is_flag=True,
    default=False,
    help="Show raw event stream instead of aggregated ticks.",
)
@click.option(
    "--detail",
    is_flag=True,
    default=False,
    help="Append a session-grouped detail panel (worktree contention).",
)
@handle_errors
def board(
    once: bool,
    interval: int,
    client_filter: str | None,
    raw_events: bool,
    detail: bool,
) -> None:
    """Lane x stage pipeline cockpit (RFC 0005 D1).

    Displays all dev-queue tickets grouped by client -> lane -> stage.
    Reads state lock-free; does not reconcile or mutate.

    Use --once for a static snapshot (CI-friendly).
    """
    run_board(
        once=once,
        interval=interval,
        client_filter=client_filter,
        raw_events=raw_events,
        detail=detail,
    )
