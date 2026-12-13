"""The ``cw skills`` command group (RFC 0022 K4, GitHub #4111).

``cw skills install`` copies the skills, commands, agents and scripts packaged
in the installed wheel into ``~/.claude``. It is the release-install path; a
checkout keeps ``scripts/install-skills.sh``, which links instead of copying.

Exit codes: 0 nothing refused, 1 one or more refusals (everything else is
still installed) or a ``CwError``, 2 usage.
"""

from __future__ import annotations

from pathlib import Path

import click

import cw
from cw.cli._base import handle_errors, main
from cw.exceptions import CwError
from cw.skills_bundle import load_bundle
from cw.skills_install import Action, ActionKind, InstallReport, install_skills

_NO_BUNDLE = (
    "this cw install carries no packaged skills (editable or source-tree "
    "install). From a checkout, run scripts/install-skills.sh."
)
_FORCE_HINT = "Re-run with --force to overwrite; each current copy is backed up first."


@main.group("skills", help="Install cw's bundled skills into ~/.claude.")
def skills_group() -> None:
    """Skills installation commands."""


def _action_line(action: Action) -> str | None:
    """Render one stdout line; None for actions that print nothing there."""
    if action.kind is ActionKind.REPLACED_LINK:
        return f"replaced link {action.path} (was {action.link_target})"
    if action.kind is ActionKind.BACKED_UP:
        return f"backed up {action.path} -> {action.backup}"
    if action.kind in (ActionKind.WROTE, ActionKind.PRUNED):
        return f"{action.kind} {action.path}"
    return None


def _render(report: InstallReport, claude_home: Path, skipped: str) -> None:
    for action in report.actions:
        if action.kind is ActionKind.REFUSED:
            click.echo(f"refused {action.path}: {action.reason}", err=True)
            continue
        line = _action_line(action)
        if line is not None:
            click.echo(line)
    click.echo(skipped)
    click.echo(
        f"cw {cw.__version__} -> {claude_home}: "
        f"{report.count(ActionKind.WROTE)} written, "
        f"{report.count(ActionKind.UNCHANGED)} unchanged, "
        f"{report.count(ActionKind.PRUNED)} pruned, "
        f"{report.count(ActionKind.REFUSED)} refused"
    )


@skills_group.command(
    "install",
    help="Copy the packaged skills, commands, agents and scripts into ~/.claude.",
)
@click.option(
    "--force",
    is_flag=True,
    help=(
        "Overwrite or remove files cw did not write or that were edited; "
        "each current copy is backed up first."
    ),
)
@handle_errors
def install(force: bool) -> None:
    """Copy the packaged bundle into ``~/.claude``."""
    bundle = load_bundle()
    if bundle is None:
        raise CwError(_NO_BUNDLE)
    claude_home = Path.home() / ".claude"
    report = install_skills(claude_home, bundle, cw_version=cw.__version__, force=force)
    _render(
        report,
        claude_home,
        f"skipped {bundle.project_scoped} project-scoped files and "
        f"{bundle.excluded_scripts} repo-only scripts",
    )
    if report.count(ActionKind.REFUSED):
        click.echo(_FORCE_HINT, err=True)
        raise click.exceptions.Exit(1)
