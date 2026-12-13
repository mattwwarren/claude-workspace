"""MCP channel server commands (``pr-channel`` and ``queue-channel`` groups)."""

from __future__ import annotations

import click

from cw.cli._base import main


@main.group(name="pr-channel")
def pr_channel() -> None:
    """PR channel server: push MCP notifications to subscribed Claude sessions."""


@pr_channel.command(name="proxy")
@click.option(
    "--client-id",
    default=None,
    help=(
        "Client to scope to: forward only PR events for that client's repo. "
        "CW_PR_EVENTS_CLIENT_ID is equivalent."
    ),
)
@click.option(
    "--all-repos",
    is_flag=True,
    default=False,
    help=(
        "Forward pr-events for every repo, unfiltered by client (skips "
        "per-client repo resolution entirely). The default with --client-id "
        "is scoped to that client's resolved repo and fails closed -- "
        "forwards nothing, not everything -- if resolution fails; pass "
        "--all-repos for an intentionally unfiltered stream."
    ),
)
def pr_channel_proxy(client_id: str | None, all_repos: bool) -> None:
    """Start the MCP stdio proxy for cw-pr-events (add to .mcp.json)."""
    from cw.cw_pr_events_channel import run_proxy

    run_proxy(client_id=client_id, all_repos=all_repos)


@pr_channel.command(name="serve")
@click.option("--port", default=8788, type=int, show_default=True)
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option(
    "--allow-unsigned",
    is_flag=True,
    default=False,
    help=(
        "Accept unsigned /pr-event requests when CW_PR_EVENTS_HMAC_SECRET is "
        "unset (#1127). Off by default: without a secret configured, "
        "unsigned requests are rejected with 401. Only pass this if you "
        "understand the blast radius of an unauthenticated, internet-facing "
        "endpoint (see docs/dispatch-runbook.md)."
    ),
)
def pr_channel_serve(port: int, host: str, allow_unsigned: bool) -> None:
    """Start the cw-pr-events MCP channel server.

    Defaults mirror ``cw.cw_pr_events_server.DEFAULT_HOST`` / ``DEFAULT_PORT`` —
    kept inline here so the click decorators don't trigger an eager import of
    ``starlette`` (lives in the ``[mcp]`` optional-deps extra).
    """
    from cw.cw_pr_events_server import serve as _serve

    _serve(host=host, port=port, allow_unsigned=allow_unsigned)


@main.group(name="queue-channel")
def queue_channel() -> None:
    """Queue channel server: push MCP notifications to subscribed Claude sessions."""


@queue_channel.command(name="proxy")
@click.option(
    "--client-id",
    default=None,
    help=(
        "Client to scope to: forward only events for that client. "
        "CW_QUEUE_EVENTS_CLIENT_ID is equivalent."
    ),
)
def queue_channel_proxy(client_id: str | None) -> None:
    """Start the MCP stdio proxy for cw-queue-events (add to .mcp.json)."""
    from cw.cw_queue_events_channel import run_proxy

    run_proxy(client_id=client_id)


@queue_channel.command(name="serve")
@click.option("--port", default=8789, type=int, show_default=True)
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    help=(
        "Address to bind. The /operator/ routes carry no authentication and are "
        "for loopback use: a non-loopback address exposes parked rows and "
        "presence, as it already exposes /sse/operator events."
    ),
)
def queue_channel_serve(port: int, host: str) -> None:
    """Start the cw-queue-events MCP channel server.

    Defaults mirror ``cw.cw_queue_events_server.DEFAULT_HOST`` / ``DEFAULT_PORT`` —
    kept inline here so the click decorators don't trigger an eager import of
    ``starlette`` (lives in the ``[mcp]`` optional-deps extra).
    """
    from cw.cw_queue_events_server import serve as _serve

    _serve(host=host, port=port)


@main.group(name="operator-channel")
def operator_channel() -> None:
    """Operator channel: push MCP notifications filtered for operator attention."""


@operator_channel.command(name="proxy")
@click.option(
    "--client-id",
    default=None,
    help=(
        "Initial subscription client; default: inferred from the current "
        "directory. CW_OPERATOR_EVENTS_CLIENT_ID is equivalent."
    ),
)
def operator_channel_proxy(client_id: str | None) -> None:
    """Start the MCP stdio proxy for cw-operator (add to .mcp.json)."""
    from cw.cli._worker_guard import in_dispatch_worker
    from cw.operator_proxy import run_proxy

    run_proxy(client_id=client_id, dispatch_worker=in_dispatch_worker())


@operator_channel.command(name="continuity")
@click.option("--client-id", required=True)
@click.option("--ticket", required=True)
@click.option(
    "--adapter",
    type=click.Choice(["tools", "claude"]),
    default="tools",
    show_default=True,
)
def operator_continuity(client_id: str, ticket: str, adapter: str) -> None:
    """Serve one granted ticket over MCP stdio with CW_OPERATOR_TOKEN.

    Tools mode supports manual inspection and conditional actions. Idle delivery
    is unsupported there. Opt into claude only with an enabled Claude channel
    and the queue-channel server running. Reconnect after a grant changes.
    """
    import os

    from cw.exceptions import CwError
    from cw.operator_continuity import Operator

    try:
        from cw.operator_mcp import run_proxy
    except ImportError as exc:
        msg = "Install cw[mcp] for operator tools."
        raise click.ClickException(msg) from exc
    operator = Operator(client_id, ticket, os.environ.pop("CW_OPERATOR_TOKEN", ""))
    try:
        operator.view(ticket)
    except (CwError, ValueError, OSError) as exc:
        msg = "Operator grant unavailable."
        raise click.ClickException(msg) from exc
    run_proxy(operator, adapter=adapter)
