"""Maintenance and inspection commands: doctor, upgrade-workers, init, schema, board."""

from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import click
import yaml

from cw.board import run_board
from cw.cli._base import _complete_client, handle_errors, main
from cw.cli.routed_named_close import close_named_routed_result_sessions
from cw.config import init_client, load_clients, load_orchestrator_config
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
from cw.executor import ClaudeNativeExecutor
from cw.gh.probes import check_merge_handoff
from cw.models import Stage, StageExecutorConfig
from cw.onboarding import (
    CW_ALLOWLIST_ENTRY,
    VALUE_TRUE,
    VALUE_UNREADABLE,
    VALUE_UNSET,
    MergeOutcome,
    install_claude_md_snippet,
    install_cw_allowlist,
    install_sessionstart_hook,
    register_mcp_servers,
    user_settings_path,
)
from cw.schema import REGISTRY, format_json, format_tldr
from cw.setup_record import (
    MergeDefaultSetup,
    record_after,
    record_before,
    record_install,
    remove_client_setup,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.gh.probes import MergeHandoff
    from cw.models import OrchestratorConfig
    from cw.onboarding import MergeDefault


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
      worktree_setup_failed, binding_unbound,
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


@main.command(name="upgrade-workers")
@handle_errors
def upgrade_workers() -> None:
    """Restart all daemon-managed background sessions via ``claude respawn --all``.

    Run after upgrading cw or the Claude CLI so background workers pick up
    the current Claude binary. Wraps ``claude respawn --all`` (RFC 0001 Row 7);
    closes the gap previously filled by hand-rolled daemon-restart logic.

    Propagates the subprocess exit code. Surfaces stdout to the user; on
    non-zero exit also surfaces stderr.
    """
    try:
        result = subprocess.run(
            ["claude", "respawn", "--all"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as e:
        msg = (
            "claude binary not found on PATH. Install Claude Code, "
            "then re-run 'cw upgrade-workers'."
        )
        raise click.ClickException(msg) from e
    if result.stdout:
        click.echo(result.stdout, nl=False)
    if result.returncode != 0:
        if result.stderr:
            click.echo(result.stderr, nl=False, err=True)
        raise click.exceptions.Exit(result.returncode)


def _run_onboarding_steps(workspace: Path, name: str) -> None:
    """Call all four onboarding functions and print the four status lines.

    Each write is recorded in the client's setup record for ``--remove``.
    """
    claude_dir = workspace / ".claude"
    mcp_changed = record_install(
        name,
        workspace / ".mcp.json",
        lambda seal: register_mcp_servers(workspace, name, on_write=seal),
    )
    allow_changed = record_install(
        name, user_settings_path(), lambda seal: install_cw_allowlist(on_write=seal)
    )
    hook_changed = record_install(
        name,
        claude_dir / "settings.json",
        lambda seal: install_sessionstart_hook(workspace, on_write=seal),
    )
    md_changed = record_install(
        name,
        claude_dir / "CLAUDE.md",
        lambda seal: install_claude_md_snippet(workspace, on_write=seal),
    )
    mcp_status = "registered" if mcp_changed else "unchanged"
    click.echo(f"  .mcp.json              — MCP servers {mcp_status}")
    click.echo(
        f"  ~/.claude/settings.json — {CW_ALLOWLIST_ENTRY} allow entry "
        f"{'added' if allow_changed else 'unchanged'}"
    )
    click.echo(
        f"  .claude/settings.json  — SessionStart hook "
        f"{'added' if hook_changed else 'unchanged'}"
    )
    click.echo(
        f"  .claude/CLAUDE.md      — cw snippet "
        f"{'written' if md_changed else 'unchanged'}"
    )


def _onboard_or_warn(path: Path, name: str, *, no_onboarding: bool) -> None:
    """Run onboarding steps, or say what skipping them leaves out."""
    if not no_onboarding:
        click.echo()
        click.echo("Agent onboarding:")
        _run_onboarding_steps(path, name)
    else:
        click.echo(
            "Onboarding skipped (optional). It would add the MCP servers in "
            f".mcp.json, the global {CW_ALLOWLIST_ENTRY} allow entry, the "
            "SessionStart hook and the CLAUDE.md snippet. A headless worker without "
            "the allow entry may be denied cw calls."
        )


def _print_init_next_steps(name: str, *, no_onboarding: bool) -> None:
    """Print post-init guidance, naming onboarding as optional if it was skipped."""
    click.echo()
    click.echo("Next steps:")
    if no_onboarding:
        click.echo(f"  cw init {name} --onboard-only  # Add onboarding (optional)")
    click.echo(
        "  cw skills install            "
        "# Then run /guided-issue <ticket-id> in Claude Code"
    )
    click.echo("  cw config                    # View configuration")


def _onboard_existing(name: str) -> None:
    """``--onboard-only``: the onboarding steps, never the merge default."""
    client = load_clients().get(name)
    if client is None:
        msg = f"Client '{name}' not found — run 'cw init {name} --path <repo>' first"
        raise CwError(msg)
    _run_onboarding_steps(client.workspace_path, name)
    click.echo(f"Onboarding complete for '{name}'.")


_MERGE_PROMPT = "Let cw arm auto-merge (unattended merge)?"


def _merge_flag_conflict(
    *, modes: dict[str, bool], dry_run: bool, auto_merge: bool | None
) -> str | None:
    """The message for a conflicting combination of init's mode flags, else None."""
    chosen = [flag for flag, is_set in modes.items() if is_set]
    if len(chosen) > 1:
        return f"{chosen[0]} and {chosen[1]} are mutually exclusive"
    if dry_run and not modes["--remove"]:
        return "--dry-run needs --remove"
    if auto_merge is not None and chosen and chosen[0] != "--no-onboarding":
        return f"--auto-merge/--no-auto-merge cannot be used with {chosen[0]}"
    return None


def _run_removal(name: str, *, dry_run: bool) -> None:
    """``cw init NAME --remove``: print each step, previewed or done."""
    steps = remove_client_setup(name, dry_run=dry_run)
    click.echo(f"{'Would undo' if dry_run else 'Undid'} the setup of '{name}':")
    for step in steps:
        click.echo(f"  {step}")


def _run_recording(
    name: str, before: tuple[Path, ...], after: tuple[Path, ...]
) -> None:
    """``--record-before`` / ``--record-after``, around ``/setup``'s own edits."""
    for path in record_before(name, before) if before else ():
        click.echo(f"captured: {path}")
    for path, state in record_after(name, after) if after else ():
        click.echo(f"{state}: {path}")


def _report_merge_default(result: MergeDefault, *, flag_given: bool) -> None:
    """Say which file and value the merge setting has now."""
    click.echo()
    click.echo("Merge setting:")
    if result.outcome is MergeOutcome.WRITTEN:
        meaning = (
            "cw may arm auto-merge" if result.value == VALUE_TRUE else "a human merges"
        )
        click.echo(f"  wrote {result.path}: pr.auto_merge: {result.value} ({meaning})")
    elif result.value == VALUE_UNSET:
        click.echo(
            "  unset: current behavior allows arming. Set pr.auto_merge: false "
            "(human merges) or true"
        )
    elif result.value == VALUE_UNREADABLE:
        click.echo("  unreadable: cw refuses to arm auto-merge until it is fixed")
    else:
        click.echo(f"  unchanged: pr.auto_merge: {result.value}")
    if flag_given and result.outcome is not MergeOutcome.WRITTEN:
        click.echo(
            "  --auto-merge/--no-auto-merge was not applied: nothing overwritten"
        )
    if result.note:
        click.echo(f"  note: {result.note}")


def _rerun_command(name: str, setup: MergeDefaultSetup, *, no_onboarding: bool) -> str:
    """The ``cw init`` command that repeats this run with ``--auto-merge``."""
    command = ["cw", "init", name, "--path", str(setup.workspace), "--auto-merge"]
    if setup.branch != "main":
        command += ["--branch", setup.branch]
    if no_onboarding:
        command.append("--no-onboarding")
    return shlex.join(command)


def _handoff_remedy(name: str, setup: MergeDefaultSetup, *, no_onboarding: bool) -> str:
    """How to reach ``true`` after an unverified handoff.

    ``--remove`` deletes only what this run wrote, so a setting that was already
    there can only be edited by hand.
    """
    result = setup.result
    config = result.path if result is not None else None
    by_hand = f"edit {config or 'the committed .claude/project-config.yaml'} by hand"
    if result is None or result.outcome is not MergeOutcome.WRITTEN:
        return f"Then {by_hand}."
    rerun = _rerun_command(name, setup, no_onboarding=no_onboarding)
    return f"Then run cw init {name} --remove and {rerun}, or {by_hand}."


def _report_handoff(
    name: str,
    setup: MergeDefaultSetup,
    handoff: MergeHandoff,
    *,
    no_onboarding: bool,
) -> None:
    """Print what the merge-handoff check read, or what it could not."""
    if handoff.verified:
        click.echo(f"  your permission: {handoff.permission}")
        click.echo(f"  can push and merge: {', '.join(handoff.pushers)}")
        for number in handoff.armed:
            click.echo(f"  note: PR #{number} already has auto-merge armed")
        return
    click.echo("The merge handoff could not be verified:", err=True)
    for fact in handoff.missing:
        click.echo(f"  missing: {fact}", err=True)
    click.echo(
        "Run gh auth login with an account that has push access, with origin "
        "pointing at the GitHub repository. "
        + _handoff_remedy(name, setup, no_onboarding=no_onboarding),
        err=True,
    )


def _merge_problem(setup: MergeDefaultSetup, handoff: MergeHandoff | None) -> bool:
    """Whether a wanted ``true`` was not verified or not written; reports the rest."""
    if not setup.want_true:
        return False
    if setup.true_error:
        click.echo(
            f"pr.auto_merge stays false: {setup.true_error}. The client is registered.",
            err=True,
        )
        return True
    if handoff is None:
        click.echo(
            "pr.auto_merge stays false: the merge handoff was not verified", err=True
        )
        return True
    return not handoff.verified


def _add_client(
    name: str,
    path: Path,
    branch: str,
    *,
    auto_merge: bool | None,
    interactive: bool,
    no_onboarding: bool,
) -> None:
    """Register a client with its merge default, then onboard and report.

    The handoff check runs before any lock is taken; ``init_client`` writes
    ``false`` before the registration and a verified ``true`` only after it.
    """
    setup = MergeDefaultSetup(name, path, branch)
    found = setup.inspect()
    outcome = found.outcome
    if interactive and auto_merge is None and outcome is MergeOutcome.WRITTEN:
        auto_merge = click.confirm(_MERGE_PROMPT, default=False)
    setup.want_true = auto_merge is True
    handoff = None
    if setup.want_true and outcome in (MergeOutcome.WRITTEN, MergeOutcome.EXISTING):
        root = found.path.parent.parent if found.path is not None else path
        handoff = check_merge_handoff(root)
        setup.verified = handoff.verified

    # bounded=True (#2501): operator command; only input validation and reads
    # precede the clients lock, so a held lock is a clean retry, not a hang.
    init_client(
        name,
        path,
        default_branch=branch,
        bounded=True,
        before_write=setup.before_write,
        after_write=setup.after_write,
    )
    click.echo(f"Added client '{name}' to configuration.")
    if setup.result is not None:
        _report_merge_default(setup.result, flag_given=auto_merge is not None)
    _onboard_or_warn(path, name, no_onboarding=no_onboarding)
    _print_init_next_steps(name, no_onboarding=no_onboarding)
    if handoff is not None:
        _report_handoff(name, setup, handoff, no_onboarding=no_onboarding)
    if _merge_problem(setup, handoff):
        raise click.exceptions.Exit(1)


@main.command(name="init")
@click.argument("name", required=False, default=None)
@click.option(
    "--path",
    "-p",
    type=click.Path(exists=True, file_okay=False, resolve_path=True, path_type=Path),
    default=None,
    help="Path to the project repository.",
)
@click.option("--branch", "-b", default="main", help="Default branch name.")
@click.option(
    "--no-onboarding/--onboarding",
    default=False,
    help="Skip all agent-onboarding steps (MCP servers, allowlist, hooks, CLAUDE.md).",
)
@click.option(
    "--onboard-only",
    is_flag=True,
    default=False,
    help="Run onboarding steps only; skip init_client (client must already exist).",
)
@click.option(
    "--auto-merge/--no-auto-merge",
    default=None,
    help=(
        "Merge setting written for a new repository (default: a human merges). "
        "--auto-merge first verifies who can merge and whether auto-merge is off "
        "for open PRs; an existing setting is never overwritten."
    ),
)
@click.option(
    "--remove",
    is_flag=True,
    default=False,
    help="Undo this client's setup: its registry entry and the files setup wrote.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="With --remove: print the steps and change nothing.",
)
@click.option(
    "--record-before",
    multiple=True,
    type=click.Path(path_type=Path),
    help="Record a file for --remove before /setup edits it (repeatable).",
)
@click.option(
    "--record-after",
    multiple=True,
    type=click.Path(path_type=Path),
    help="Record a file again right after /setup edited it (repeatable).",
)
@handle_errors
def init(
    name: str | None,
    path: Path | None,
    branch: str,
    no_onboarding: bool,
    onboard_only: bool,
    auto_merge: bool | None,
    remove: bool,
    dry_run: bool,
    record_before: tuple[Path, ...],
    record_after: tuple[Path, ...],
) -> None:
    """Initialize a new client configuration.

    \b
    Non-interactive (scriptable):
      cw init my-project --path /path/to/repo
      cw init my-project --path /path/to/repo --branch develop

    \b
    Interactive (human-friendly):
      cw init

    \b
    Re-run onboarding for an existing client:
      cw init my-project --onboard-only

    \b
    Undo a client's setup (preview first):
      cw init my-project --remove --dry-run
      cw init my-project --remove
    """
    modes = {
        "--no-onboarding": no_onboarding,
        "--onboard-only": onboard_only,
        "--remove": remove,
        "--record-before": bool(record_before),
        "--record-after": bool(record_after),
    }
    conflict = _merge_flag_conflict(modes=modes, dry_run=dry_run, auto_merge=auto_merge)
    if conflict is not None:
        raise CwError(conflict)
    mode = next(
        (flag for flag, on in modes.items() if on and flag != "--no-onboarding"), None
    )
    if mode is not None:
        if name is None:
            msg = f"Name is required with {mode}"
            raise CwError(msg)
        if remove:
            _run_removal(name, dry_run=dry_run)
        elif onboard_only:
            _onboard_existing(name)
        else:
            _run_recording(name, record_before, record_after)
        return

    interactive = name is None
    if name is None:
        # Interactive mode
        name = click.prompt("Client name")
        if path is None:
            path_str = click.prompt("Repository path", type=str)
            resolved = Path(path_str).resolve()
            if not resolved.is_dir():
                msg = f"Path does not exist or is not a directory: {resolved}"
                raise CwError(msg)
            path = resolved
        branch = click.prompt("Default branch", default=branch)

    if path is None:
        msg = (
            "Path is required: use --path or run without arguments for interactive mode"
        )
        raise CwError(msg)

    _add_client(
        name,
        path,
        branch,
        auto_merge=auto_merge,
        interactive=interactive,
        no_onboarding=no_onboarding,
    )


# --- Schema command group ---


@main.group()
def schema() -> None:
    """Inspect Pydantic model schemas for AutoDevResult, TicketTask, Session."""


@schema.command(name="list")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON array.")
def schema_list(as_json: bool) -> None:
    """List available schema names."""
    names = sorted(REGISTRY)
    if as_json:
        click.echo(json.dumps(names))
    else:
        for name in names:
            click.echo(name)


@schema.command(name="show")
@click.argument("name")
@click.option(
    "--format",
    "fmt",
    default="tldr",
    type=click.Choice(["json", "tldr"]),
    show_default=True,
    help="Output format. 'json' is raw model_json_schema() (no envelope).",
)
def schema_show(name: str, fmt: str) -> None:
    """Show schema for NAME.

    \b
    Available schemas: auto-dev-result, bindings, harness-capabilities,
    pr-channel-event, review-engine-manifest, review-engine-summary,
    review-history, review-verdict, session, ticket-task, ticket-view.

    --format=json outputs raw model_json_schema() with no cw_version or
    other envelope.  --format=tldr (default) outputs a compact human-
    readable field table plus enum tables for Status / Tier fields.
    """
    if name not in REGISTRY:
        available = ", ".join(sorted(REGISTRY))
        msg = f"Unknown schema {name!r}. Available: {available}"
        raise click.UsageError(msg)
    model_cls = REGISTRY[name]
    if fmt == "json":
        click.echo(format_json(model_cls))
    else:
        click.echo(format_tldr(model_cls))


@schema.command(name="stage-output")
@click.argument("stage")
def schema_stage_output(stage: str) -> None:
    """Show the sentinel JSON schema for STAGE.

    STAGE must be one of: harden, plan, impl, review, finalize.
    # Why: bridge — every stage returns the AutoDevResult contract until
    # per-stage models land (RFC 0005, post-A3)
    """
    try:
        stage_enum = Stage(stage)
    except ValueError as exc:
        valid = ", ".join(s.value for s in Stage)
        msg = f"Unknown stage {stage!r}. Valid stages: {valid}"
        raise click.UsageError(msg) from exc
    executor = ClaudeNativeExecutor(config=StageExecutorConfig())
    schema_dict = executor.stage_sentinel_schema(stage_enum)
    click.echo(json.dumps(schema_dict, indent=2))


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
