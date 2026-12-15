"""``cw dev-queue usage-limit clear`` -- lift a usage-limit window early (#3547).

Order (ADR-0019): unlocked reads build the plan; nothing to clear or
``--dry-run`` stops there. Then the operator login is resolved and, unless
``--force``, the account is probed, both with no lock held. Only then does
:func:`cw.usage_limit_window.apply_usage_limit_clear` take its two STATE
locks in sequence (window and clear mark, then row release), and records the
audit event after both are released. A failed event write after the state
change does not roll the clear back: the command prints what was cleared and
exits non-zero. A probe ERROR fails closed: the clear refuses and names
``--force``; the probe runs once, with no retry.

``cw dev-queue usage-limit clear-codex`` (#4171) lifts the host-wide codex
hold. It takes no client and runs no probe: the hold is one sidecar key, the
clear is one locked mutate, and the audit event follows it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import click

from cw.cli._base import _complete_client, handle_errors
from cw.codex_limit_window import (
    clear_codex_usage_limit,
    load_codex_usage_limited_until,
    record_codex_usage_limit_cleared,
)
from cw.config import get_client
from cw.exceptions import CwError
from cw.lane_pause import iso_z
from cw.operator_identity import resolve_actor_or_empty
from cw.usage_limit_probe import ProbeVerdict, probe_account_usage_limit
from cw.usage_limit_window import (
    apply_usage_limit_clear,
    clear_summary_lines,
    display_instant,
    plan_usage_limit_clear,
)

from ._group import dev_queue

if TYPE_CHECKING:
    from cw.models import ClientConfig
    from cw.usage_limit_window import ClearPlan

_PROBE_SKIPPED = "skipped"


def _dry_run_lines(plan: ClearPlan) -> list[str]:
    """The ``--dry-run`` report; the release and note lines only when rows qualify."""
    if plan.window_until is None:
        lines = [f"dry run: no active usage-limit window for {plan.client}"]
    else:
        lines = [
            f"dry run: would clear usage-limit window for {plan.client}"
            f" (until {display_instant(plan.window_until)})"
        ]
    lines += [
        f"dry run: would release {row.ticket_id}: next_eligible_at"
        f" {display_instant(row.stamp)} -> {display_instant(row.restore_to)}"
        for row in plan.rows
    ]
    if plan.rows:
        lines.append(
            "dry run: note: next_eligible_at is shared by usage-limit, spawn-error"
            " and worktree waits; every future stamp on the client's pending rows"
            " is released"
        )
    lines.append("dry run: no changes made")
    return lines


def _probe_verdict(client_cfg: ClientConfig, *, force: bool) -> str:
    """Run the account probe unless *force*; refuse on LIMITED or ERROR."""
    if force:
        return _PROBE_SKIPPED
    result = probe_account_usage_limit(client_cfg.worker_model)
    if result.verdict is ProbeVerdict.LIMITED:
        msg = (
            f"refusing to clear {client_cfg.name}: the account probe reports the"
            f" usage limit is still in effect ({result.detail}). Re-run with"
            " --force to clear anyway."
        )
        raise CwError(msg)
    if result.verdict is ProbeVerdict.ERROR:
        msg = (
            f"refusing to clear {client_cfg.name}: the account probe could not"
            f" determine the account state ({result.detail}). Re-run with --force"
            " to clear without probing."
        )
        raise CwError(msg)
    return result.verdict.value


def _echo(lines: list[str]) -> None:
    for line in lines:
        click.echo(line)


@dev_queue.group(
    name="usage-limit",
    help="Inspect and clear usage-limit back-off windows.",
)
def usage_limit() -> None:
    """Group for the usage-limit window commands."""


@usage_limit.command(
    name="clear",
    help=(
        "Lift a client's usage-limit back-off window early, after the account"
        " limit was reset by hand."
    ),
)
@click.option(
    "--client",
    "-c",
    required=True,
    shell_complete=_complete_client,
    help="Client whose window to clear.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Print what would be cleared; change nothing and run no probe.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Skip the account probe and clear even if the account may still be limited.",
)
@handle_errors
def usage_limit_clear(client: str, dry_run: bool, force: bool) -> None:
    client_cfg = get_client(client)
    plan = plan_usage_limit_clear(client)
    if plan.is_empty:
        click.echo(
            f"nothing to clear for {client}: no active usage-limit window and no"
            " waiting rows"
        )
        return
    if dry_run:
        _echo(_dry_run_lines(plan))
        return
    actor = resolve_actor_or_empty(client_cfg, context=f"usage-limit clear {client}")
    verdict = _probe_verdict(client_cfg, force=force)
    result = apply_usage_limit_clear(
        plan, actor=actor, forced=force, probe_verdict=verdict
    )
    _echo(clear_summary_lines(result))


_NOTHING_TO_CLEAR_CODEX = "nothing to clear: no active codex usage-limit hold"


@usage_limit.command(
    name="clear-codex",
    help=(
        "Lift the host-wide codex usage-limit hold early, after the codex limit"
        " was reset."
    ),
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Print what would be cleared; change nothing.",
)
@handle_errors
def usage_limit_clear_codex(dry_run: bool) -> None:
    if dry_run:
        until = load_codex_usage_limited_until()
        if until is None:
            click.echo(_NOTHING_TO_CLEAR_CODEX)
            return
        _echo(
            [
                "dry run: would clear the codex usage-limit hold"
                f" (until {iso_z(until)})",
                "dry run: no changes made",
            ]
        )
        return
    try:
        removed = clear_codex_usage_limit()
    except OSError as exc:
        msg = f"could not clear the codex usage-limit hold: {exc}"
        raise CwError(msg) from exc
    if removed is None:
        click.echo(_NOTHING_TO_CLEAR_CODEX)
        return
    try:
        record_codex_usage_limit_cleared(removed)
    except OSError as exc:
        msg = (
            f"the codex usage-limit hold was cleared (was until {iso_z(removed)})"
            " but the dispatch.usage_limit_cleared audit event could not be"
            f" recorded: {exc}"
        )
        raise CwError(msg) from exc
    _echo(
        [
            f"cleared the codex usage-limit hold (was until {iso_z(removed)})",
            "a running dispatch loop re-reads the hold on its next tick;"
            " no restart needed",
        ]
    )
