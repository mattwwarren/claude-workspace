"""``cw init``: client registration, onboarding, merge default and removal."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import TYPE_CHECKING

import click

from cw.cli._base import handle_errors, main
from cw.config import init_client, load_clients
from cw.exceptions import CwError
from cw.gh.probes import check_merge_handoff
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
from cw.setup_record import (
    MergeDefaultSetup,
    record_after,
    record_before,
    record_install,
    remove_client_setup,
)

if TYPE_CHECKING:
    from cw.gh.probes import MergeHandoff
    from cw.onboarding import MergeDefault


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
