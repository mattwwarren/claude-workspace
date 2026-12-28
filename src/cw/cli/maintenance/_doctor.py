"""``cw doctor``: the health report and its confirmed, scoped reap paths."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import click
import yaml

from cw.cli._base import _complete_client, handle_errors, main
from cw.cli.routed_named_close import close_named_routed_result_sessions
from cw.config import load_orchestrator_config
from cw.doctor import (
    DoctorReport,
    ReapScope,
    WedgeFinding,
    _reap_session_by_selector,
    format_report,
    format_report_json,
    run_doctor,
)
from cw.doctor.routed_result_wedge import (
    WEDGE_ROUTED_RESULT_STRANDED,
    reap_routed_result_findings,
)
from cw.exceptions import CwError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.models import OrchestratorConfig


def _require_routed_confirmation(
    report: DoctorReport, session_ids: Sequence[str | None], hint: str
) -> None:
    """Return a structured confirmation response for machine callers."""
    data = json.loads(format_report_json(report))
    data["confirmation_required"] = True
    data["routed_result_session_ids"] = list(session_ids)
    data["confirmation_hint"] = hint
    click.echo(json.dumps(data, indent=2))
    raise click.exceptions.Exit(0 if report.ok else 1)


def _select_routed_findings(
    report: DoctorReport,
    routed: list[WedgeFinding],
    *,
    as_json: bool,
    yes: bool,
    requested_ids: set[str],
) -> list[WedgeFinding]:
    """Select class-11 records without granting an unscoped batch close."""
    if as_json and not yes:
        _require_routed_confirmation(
            report,
            [finding.session_id for finding in routed],
            "rerun with --yes and --routed-session-id for each session",
        )
    if yes and len(routed) > 1 and not requested_ids:
        if as_json:
            _require_routed_confirmation(
                report,
                [finding.session_id for finding in routed],
                "provide --routed-session-id for every session",
            )
        message = (
            "--yes requires --routed-session-id for each routed-result "
            "session when more than one is found"
        )
        raise click.ClickException(message)
    if requested_ids:
        return [finding for finding in routed if finding.session_id in requested_ids]
    if yes:
        return routed[:1]
    return [
        finding
        for finding in routed
        if click.confirm(
            f"Close routed-result session {finding.session_id}?", default=False
        )
    ]


def _load_named_config() -> OrchestratorConfig:
    """orchestrator.yaml for the named close; a read failure closes nothing.

    ``ConfigValidationError`` is already a :class:`CwError`; the two other
    failures the loader can raise are wrapped so ``handle_errors`` renders
    every one as exit 1 and the flow never reaches the general reaper.
    """
    try:
        return load_orchestrator_config()
    except (OSError, yaml.YAMLError) as exc:
        msg = (
            "Cannot read orchestrator.yaml for the named routed-result close:"
            f" {exc}. Nothing was closed."
        )
        raise CwError(msg) from exc


def _reap_named_routed_sessions(
    report: DoctorReport, *, as_json: bool, yes: bool, ids: tuple[str, ...]
) -> bool:
    """Close each ``--routed-session-id`` now (#2708); True when all closed.

    Naming an id is the confirmation interactively; a ``--json`` caller still
    needs ``--yes``. Every result line goes to stderr, so stdout stays one
    report document and the exit code carries success.
    """
    requested = list(dict.fromkeys(ids))
    if as_json and not yes:
        _require_routed_confirmation(
            report,
            requested,
            "rerun with --yes to close the requested routed-result sessions",
        )
    closed = close_named_routed_result_sessions(requested, config=_load_named_config())
    return len(closed) == len(requested)


def _reap_routed_report(
    report: DoctorReport,
    *,
    as_json: bool,
    yes: bool,
    routed_session_ids: tuple[str, ...],
    session: str | None,
) -> tuple[DoctorReport, bool]:
    """Run only the explicitly confirmed class-11 close path.

    Returns the report and whether every named id was closed. Ids given with
    ``--routed-session-id`` (no positional *session*) take the named close,
    which skips the debounced findings; a positional selector keeps the
    finding-based close.
    """
    if session is None and routed_session_ids:
        named_ok = _reap_named_routed_sessions(
            report, as_json=as_json, yes=yes, ids=routed_session_ids
        )
        return report, named_ok
    routed = [
        finding
        for finding in report.wedge_findings
        if finding.wedge_class == WEDGE_ROUTED_RESULT_STRANDED
    ]
    if not as_json:
        click.echo("cw doctor --reap will close these routed-result sessions:")
        for finding in routed:
            click.echo(f"  session={finding.session_id} ticket={finding.ticket_id}")
    selected = _select_routed_findings(
        report,
        routed,
        as_json=as_json,
        yes=yes,
        requested_ids=set(routed_session_ids),
    )
    if selected:
        reap_routed_result_findings(selected)
    return report, True


def _run_general_reap_before_routed_close(
    report: DoctorReport,
    *,
    session: str | None,
    routed_session_ids: tuple[str, ...],
) -> DoctorReport:
    """Run ordinary repairs before an unscoped class-11 confirmation."""
    if session is None and not routed_session_ids:
        return run_doctor(reap=True, reap_routed_result=False)
    return report


def _scope_from_options(
    *,
    reap: bool,
    ticket: str | None,
    client: str | None,
    session: str | None,
    routed_session_ids: tuple[str, ...],
) -> ReapScope | None:
    """The ``--ticket``/``--client`` reap scope, or ``None`` when unscoped (#2716).

    Every misuse is a usage error that runs nothing, checked in this order:
    ``--client`` without ``--ticket``, ``--ticket`` without ``--reap``,
    ``--ticket`` without ``--client``, ``--ticket`` with a selector.
    """
    if client is not None and ticket is None:
        msg = "--client requires --ticket: it only scopes a reap to one ticket."
        raise click.UsageError(msg)
    if ticket is None:
        return None
    if not reap:
        msg = "--ticket requires --reap: it only scopes a reap."
        raise click.UsageError(msg)
    if client is None:
        msg = (
            "--ticket requires --client: ticket numbers repeat across clients,"
            " so name the client too."
        )
        raise click.UsageError(msg)
    if session is not None or routed_session_ids:
        msg = (
            "--ticket cannot be combined with a SESSION argument or"
            " --routed-session-id: a scoped reap does not close routed-result"
            " sessions."
        )
        raise click.UsageError(msg)
    return ReapScope(client=client, ticket_id=ticket)


def _emit_report(report: DoctorReport, *, as_json: bool, named_ok: bool) -> None:
    """Print *report* (text or ``--json``) and exit 1 unless it and *named_ok* pass."""
    if as_json:
        click.echo(format_report_json(report))
        raise click.exceptions.Exit(0 if report.ok and named_ok else 1)
    click.echo(format_report(report))
    if not (report.ok and named_ok):
        raise click.exceptions.Exit(1)


def _run_scoped_doctor(scope: ReapScope, *, as_json: bool) -> None:
    """Run the scoped reap once (no prompt, no unscoped battery) and render it."""
    _emit_report(run_doctor(reap=True, scope=scope), as_json=as_json, named_ok=True)


@main.command()
@click.option(
    "--reap",
    is_flag=True,
    help="Also reconcile state with the live multiplexer and reap phantoms.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Output report as JSON.",
)
@click.option(
    "--yes",
    is_flag=True,
    help="Confirm an explicitly scoped routed-result reap without prompting.",
)
@click.option(
    "--routed-session-id",
    "routed_session_ids",
    multiple=True,
    help=(
        "Class-11 session id to close now, skipping the staleness bucket;"
        " may be repeated."
    ),
)
@click.option(
    "--ticket",
    default=None,
    help=(
        "Scope --reap to this ticket under --client: closes, reverts and cancels"
        " nothing outside that (client, ticket). Requires --reap and --client."
    ),
)
@click.option(
    "--client",
    "-c",
    "client",
    default=None,
    shell_complete=_complete_client,
    help="Client that owns --ticket; required with --ticket.",
)
@click.argument("session", required=False, default=None)
@handle_errors
def doctor(
    reap: bool,
    session: str | None,
    as_json: bool,
    yes: bool,
    routed_session_ids: tuple[str, ...],
    ticket: str | None,
    client: str | None,
) -> None:
    """Run environment preflight checks and print a health report.

    Reports daemon health, session count, and connectivity status.
    Also checks config file locations and validity, and state file parseability.
    Exits non-zero if any check fails.

    With ``--reap``, also detects and repairs the following wedge conditions:

    \b
    wedge/task-running-no-session
      Queue task is RUNNING but has no associated live session.
      Action: revert queue task to PENDING.
      Recipe: cw doctor --reap

    \b
    wedge/task-running-completed-session
      Queue task is RUNNING but its session is already COMPLETED.
      Action: revert queue task to PENDING.
      Recipe: cw doctor --reap

    \b
    wedge/repo-ahead-of-queue (advisory only)
      Branch is pushed to remote but queue task is still RUNNING.
      No automatic mutation — inspect and resolve manually.
      Recipe: cw spawn complete <session_id> --status shipped

    \b
    wedge/active-no-daemon-entry
      ACTIVE/IDLE session has no matching daemon live entry — session crashed
      without writing a terminal sentinel (e.g. SSH push failure, OOM).
      Action: mark session COMPLETED, revert queue task to PENDING, release
      the hook context lock so the worktree can be reused.
      Recipe: cw doctor --reap

    \b
    wedge/active-routed-result-stranded
      ACTIVE/IDLE session whose result was already routed (its ticket's row
      advanced) but which never completed: no occupied row binds it, its
      transcript is stale, and it still holds a ceiling slot and worktree.
      Reported by every cw doctor run; nothing closes it automatically.
      Action (--reap only, after explicit per-session confirmation): mark
      confirmed sessions of this class COMPLETED and stop their daemon
      workers; never touches a queue row. JSON callers must provide --yes and
      explicit --routed-session-id values. A session named with
      --routed-session-id is closed immediately, without waiting for the
      staleness bucket, once its routed result is on record, no occupied row
      binds it and its worker is stopped and confirmed gone; otherwise it is
      refused with the reason on stderr and the exit code is 1.
      Recipe: cw doctor --reap, cw doctor --reap --routed-session-id <id>,
      or cw spawn close --confirmed-dead <id>

    \b
    wedge/pending-worktree-occupied (advisory only)
      PENDING queue row that dispatch has skipped as worktree_occupied for 60
      or more consecutive dispatch ticks: a live session or daemon worker
      holds its worktree and never releases it. Reported by every cw doctor
      run; --reap changes nothing for it.
      Recipe: cw dev-queue show <ticket> -c <client>; if the holder is dead,
      cw spawn close --confirmed-dead <id>

    \b
    wedge/operator-gated-park (advisory only)
      BLOCKED_ON_USER queue row parked on a deliberate operator gate
      (finalize_gate_held, stale_dispatch_gate, attempt_cap_blocked,
      adopted_head_drift, adopt_pr_state_unknown, the legacy
      adopt_pr_not_green, review_approval_gate, review_capability_unmet,
      worktree_setup_failed, plan_copy_write_failed, binding_unbound,
      binding_unreachable, binding_tool_missing, the legacy tracker_mcp_gate,
      gate_timeout, gate_not_run, or a codex_fix_* blocked reason) that
      holds a lane slot: waiting on an operator, not wedged. Reported by every cw
      doctor run; --reap leaves the queue row unchanged.
      Recipe: the row's own next command (cw dev-queue show <ticket>
      -c <client> lists it)

    With ``--reap --ticket <T> --client <C>``, the reap is scoped to that one
    (client, ticket): it reverts, collapses, cancels or reaps nothing outside
    it, and skips the global reconcile, the leaked-worker sweep and the
    routed-result close (the report names each check it ran and each it
    skipped). ``--ticket`` requires ``--reap`` and ``--client``, and cannot be
    combined with a SESSION argument or ``--routed-session-id``.

    ``--reap`` also reconciles session state against the native daemon
    roster, marking phantom sessions COMPLETED and reverting their tickets
    to PENDING.
    """
    scope = _scope_from_options(
        reap=reap,
        ticket=ticket,
        client=client,
        session=session,
        routed_session_ids=routed_session_ids,
    )
    if scope is not None:
        _run_scoped_doctor(scope, as_json=as_json)
        return
    report: DoctorReport | None = None
    named_ok = True
    if reap and session:
        scoped_report = run_doctor(reap=False)
        routed_for_session = [
            finding
            for finding in scoped_report.wedge_findings
            if finding.wedge_class == WEDGE_ROUTED_RESULT_STRANDED
            and finding.session_id == session
        ]
        if routed_for_session:
            report = scoped_report
            routed_session_ids = (session,)
        else:
            ok = _reap_session_by_selector(session, bounded=True)
            if not ok:
                click.echo(f"No session found matching {session!r}", err=True)
                raise click.exceptions.Exit(1)
            return
    if session and not reap:
        click.echo("SESSION argument has no effect without --reap", err=True)
    if reap:
        # Class-11 is deliberately isolated from the general doctor reaper:
        # its confirmation can authorize only these session-only closes.
        if report is None:
            report = run_doctor(reap=False)
        routed = [
            finding
            for finding in report.wedge_findings
            if finding.wedge_class == WEDGE_ROUTED_RESULT_STRANDED
        ]
        # An explicit routed-session scope must never fall through to the
        # unscoped doctor reaper when the finding has already disappeared.
        if routed or routed_session_ids:
            # Preserve ordinary --reap repairs before the confirmed class-11
            # close; the general pass does not handle class 11.
            report = _run_general_reap_before_routed_close(
                report, session=session, routed_session_ids=routed_session_ids
            )
            report, named_ok = _reap_routed_report(
                report,
                as_json=as_json,
                yes=yes,
                routed_session_ids=routed_session_ids,
                session=session,
            )
        else:
            report = run_doctor(reap=True, reap_routed_result=False)
    else:
        report = run_doctor(reap=False)
    report = report or run_doctor(reap=False)
    _emit_report(report, as_json=as_json, named_ok=named_ok)
