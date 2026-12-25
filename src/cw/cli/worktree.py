"""Worktree management commands."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NoReturn

import click

from cw._git import git_clean_env, run_git
from cw._util import NO_CLIENTS_MSG
from cw.changelog_sync import SyncState, sync_changelog
from cw.cli._base import _complete_client, handle_errors, main
from cw.config import get_client, load_clients
from cw.exceptions import CwError, WorktreeError
from cw.merge_probe import probe_default_merge
from cw.pr_hydrate import _resolve_repo_slug
from cw.worktree import (
    _git_dir,
    check_not_main_checkout,
    effective_worktree_bases,
)
from cw.worktree_gc import (
    GC_REMOVE_VERDICTS,
    GcVerdict,
    WorktreeGcReport,
    WorktreeGcResult,
    run_worktree_gc,
)
from cw.worktree_setup import latest_setup, prepare_worktree, record_setup

if TYPE_CHECKING:
    from cw.models import ClientConfig

_log = logging.getLogger(__name__)

_GC_VERDICT_LABEL: dict[GcVerdict, str] = {
    GcVerdict.REMOVE_MERGED: "REMOVE",
    GcVerdict.REMOVE_CLOSED: "REMOVE",
    GcVerdict.KEEP_OPEN_PR: "KEEP  ",
    GcVerdict.KEEP_NO_PR: "KEEP  ",
    GcVerdict.KEEP_CLOSED_PR: "KEEP  ",
    GcVerdict.SKIP_LOCKED: "SKIP  ",
    GcVerdict.SKIP_GH_UNAVAILABLE: "SKIP  ",
    GcVerdict.SKIP_DETACHED: "SKIP  ",
    GcVerdict.SKIP_BARE: "SKIP  ",
    GcVerdict.SKIP_DIRTY: "SKIP  ",
    GcVerdict.SKIP_LIVE: "SKIP  ",
}

_GC_VERDICT_REASON: dict[GcVerdict, str] = {
    GcVerdict.REMOVE_MERGED: "MERGED PR",
    GcVerdict.REMOVE_CLOSED: "CLOSED PR",
    GcVerdict.KEEP_OPEN_PR: "OPEN PR",
    GcVerdict.KEEP_NO_PR: "no PR",
    GcVerdict.KEEP_CLOSED_PR: "CLOSED PR (kept; use --include-closed to remove)",
    GcVerdict.SKIP_LOCKED: "locked",
    GcVerdict.SKIP_GH_UNAVAILABLE: "gh unavailable",
    GcVerdict.SKIP_DETACHED: "detached HEAD",
    GcVerdict.SKIP_BARE: "bare worktree",
    GcVerdict.SKIP_DIRTY: "dirty",
    GcVerdict.SKIP_LIVE: "live session or running task",
}


def _format_gc_result(gc_result: WorktreeGcResult, *, applied: bool) -> str:
    """Format a single GC result line."""
    label = _GC_VERDICT_LABEL[gc_result.verdict]
    branch = gc_result.entry.branch or "(detached)"
    reason = _GC_VERDICT_REASON[gc_result.verdict]

    if gc_result.pr_number is not None:
        reason = f"{reason} #{gc_result.pr_number}"

    if applied and gc_result.verdict in GC_REMOVE_VERDICTS:
        return f"  removed {branch:<20}  ({reason})"

    return f"  {label}  {branch:<20}  [{reason}]"


def _format_gc_report(report: WorktreeGcReport, *, apply: bool) -> str:
    """Render a human-readable GC report."""
    lines: list[str] = []

    if apply:
        lines.append("cw worktree gc — applying\n")
    else:
        lines.append("cw worktree gc — dry run (pass --apply to remove)\n")

    lines.extend(_format_gc_result(r, applied=apply) for r in report.results)

    n_remove = len(report.to_remove)
    n_keep = len(report.kept)
    n_skip = len(report.skipped)

    lines.append("")
    if report.capped:
        n_shown = len(report.results)
        lines.append(
            f"run capped at {n_shown} of {report.total_discovered}"
            f" (pass --limit to adjust)"
        )
    if apply:
        n_ok = n_remove - report.removal_failures
        if report.removal_failures:
            lines.append(
                f"{n_ok} removed, {report.removal_failures} failed"
                f", {n_keep} kept, {n_skip} skipped"
                f" (check logs for removal errors)"
            )
        else:
            lines.append(f"{n_remove} removed, {n_keep} kept, {n_skip} skipped")
    else:
        lines.append(f"{n_remove} to remove, {n_keep} to keep, {n_skip} skipped")

    return "\n".join(lines)


@main.group(name="worktree")
def worktree_group() -> None:
    """Worktree management commands."""


@worktree_group.command(name="gc")
@click.option(
    "--apply",
    is_flag=True,
    default=False,
    help="Remove worktrees (dry-run by default).",
)
@click.option(
    "--include-closed",
    is_flag=True,
    default=False,
    help="Also remove worktrees for CLOSED (abandoned) PRs.",
)
@click.option(
    "--client",
    "-c",
    "client_name",
    default=None,
    shell_complete=_complete_client,
    help="Limit to a specific client.",
)
@click.option(
    "--timeout",
    type=int,
    default=10,
    show_default=True,
    help="gh CLI timeout in seconds.",
)
@click.option(
    "--limit",
    type=int,
    default=100,
    show_default=True,
    help="Cap worktrees processed per client (applied after base filtering).",
)
@handle_errors
def worktree_gc(
    apply: bool,
    include_closed: bool,
    client_name: str | None,
    timeout: int,
    limit: int | None,
) -> None:
    """GC worktrees for squash-merged or closed branches.

    Checks each worktree branch's PR state via the gh CLI and removes
    worktrees where the PR is MERGED (or CLOSED with --include-closed).
    Dry-run by default; pass --apply to act.
    Locked, dirty, and live-session worktrees are always skipped.
    Runs against all configured clients whose origin remote is a github.com
    repository by default; a client whose origin is missing or not on GitHub is
    skipped. The ticket tracker is not consulted.
    """
    clients = load_clients()

    if not clients:
        click.echo(NO_CLIENTS_MSG)
        return

    if client_name is not None:
        client = clients.get(client_name)
        if client is None:
            msg = f"Client {client_name!r} not found. Run 'cw config' to list clients."
            raise CwError(msg)
        selected = {client_name: client}
    else:
        selected = dict(clients)

    any_output = False
    for name, client in selected.items():
        git_cwd = _git_dir(client)
        if _resolve_repo_slug(git_cwd) is None:
            click.echo(
                f"[{name}] skipped — origin is not a github.com repository"
                " (no origin remote, or a non-GitHub code host)"
            )
            continue

        if len(selected) > 1:
            click.echo(f"[{name}]")

        try:
            wt_bases = effective_worktree_bases(client)
            report = run_worktree_gc(
                git_cwd,
                apply=apply,
                timeout=timeout,
                include_closed=include_closed,
                worktree_bases=wt_bases,
                limit=limit,
            )
        except Exception as exc:  # noqa: BLE001 — per-client isolation: one client's
            # GC failure (of any kind) must not silently truncate the multi-client
            # sweep and hide every client ordered after it (#1389). Non-critical:
            # the operator sees exactly which client failed and can re-run
            # --client <name> to retry it; other clients are unaffected.
            _log.warning("worktree gc: %s failed: %s", name, exc, exc_info=True)
            click.echo(f"[{name}] ERROR — {exc}", err=True)
            any_output = True
            continue

        click.echo(_format_gc_report(report, apply=apply))
        click.echo(
            f"[{name}] {len(report.results)} examined / {len(report.skipped)} skipped"
        )
        any_output = True

    if not any_output:
        click.echo("No GitHub-hosted clients found.")


#: ``cw worktree merge-probe`` exit codes (#2979): no merge needed, a merge is
#: needed because it conflicts, and the probe could not tell.
_PROBE_EXIT: dict[str, int] = {
    "up_to_date": 0,
    "clean": 0,
    "conflict": 1,
    "unavailable": 3,
}


@worktree_group.command(name="merge-probe")
@click.option(
    "--worktree",
    "worktree",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    default=".",
    show_default=True,
    help="The worktree whose HEAD is probed.",
)
@click.option(
    "--base",
    required=True,
    help="Default branch; origin/<base> is probed (never fetched).",
)
@handle_errors
def worktree_merge_probe(worktree: Path, base: str) -> None:
    """Report whether merging origin/<base> into HEAD would conflict.

    Read-only and never fetches: run `git fetch origin <base>` first, or a
    stale origin/<base> reads as up_to_date or clean. Prints JSON with
    base, base_sha, state (up_to_date, clean, conflict, unavailable),
    conflicted_files and detail. Exit 0: no merge needed (up_to_date or
    clean). Exit 1: conflict, merge once and resolve. Exit 3: the probe could
    not tell; do not merge.
    """
    probe = probe_default_merge(worktree, base)
    payload = {
        "base": base,
        "base_sha": probe.base_sha,
        "state": probe.state,
        "conflicted_files": list(probe.conflicted_files),
        "detail": probe.detail,
    }
    click.echo(json.dumps(payload, indent=2))
    code = _PROBE_EXIT[probe.state]
    if code:
        raise click.exceptions.Exit(code)


#: ``cw worktree changelog-sync`` exit codes (#3190): nothing to do or one merge
#: made; a conflict or a refusal (read ``state``); git could not tell.
_SYNC_EXIT: dict[SyncState, int] = {
    SyncState.CLEAN: 0,
    SyncState.MOVED: 0,
    SyncState.CONFLICT: 1,
    SyncState.REFUSED: 1,
    SyncState.UNAVAILABLE: 3,
}


@worktree_group.command(name="changelog-sync")
@click.option(
    "--worktree",
    "worktree",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    default=".",
    show_default=True,
    help="The worktree whose HEAD is rewritten; must be a non-bare worktree.",
)
@click.option(
    "--base",
    required=True,
    help=(
        "Base branch; origin/<base> is merged (never fetched). Without"
        " --union-conflict this is the default branch (release cut); with it, a"
        " non-default base only."
    ),
)
@click.option(
    "--union-conflict",
    is_flag=True,
    default=False,
    help=(
        "Opt in: also make one plain `git merge --no-ff` of origin/<base> when"
        " both sides added CHANGELOG.md bullets (GitHub reports DIRTY, the local"
        " probe is clean). Only for a base other than the default branch; refused"
        " for the default branch; never fetches."
    ),
)
@handle_errors
def worktree_changelog_sync(worktree: Path, base: str, union_conflict: bool) -> None:
    """Re-home a CHANGELOG hunk that a release cut left in a released section.

    A PR that was green before a release cut can merge cleanly onto the new
    default branch and still land its CHANGELOG bullet inside the freshly
    released section. This merges origin/<base> into HEAD (--no-ff, one merge
    commit) with CHANGELOG.md rebuilt as origin/<base>'s text plus this branch's
    own [Unreleased] bullets, then you push plainly (never a rebase or
    force-push). It changes nothing when merging origin/<base> and HEAD, in
    either order, would leave every released section as origin/<base> has it.

    Never fetches: run `git fetch origin <base>` first, or a stale origin/<base>
    reads as clean. Prints JSON with base, base_sha, head_sha, state (clean,
    moved, conflict, refused, unavailable), disposition, conflicted_files,
    inserted and detail. Exit 0: clean (nothing to do) or moved (one merge
    commit made; head_sha is the new HEAD). Exit 1: conflict (origin/<base> does
    not merge cleanly) or refused (a changelog_* rebuild refusal; origin/<base>
    already an ancestor of HEAD while a released section still differs; a merge
    already in progress in the worktree; or dirty_worktree); nothing was changed
    either way, and only `state` tells them apart. Exit 3: unavailable (an
    unresolvable ref, a git error, git older than 2.38); the worktree is left
    as it was.

    With --union-conflict (opt-in; non-default base only) the same command also
    makes one plain `git merge --no-ff` of `origin/<base>` when this branch and
    the base both added CHANGELOG.md bullets: GitHub reports such a PR DIRTY
    because its conflict check ignores the CHANGELOG.md union merge driver,
    although the local merge is clean. The merge keeps what git itself writes
    (no rebuild; a released section that would change still takes the rebuild
    above), then you push plainly. It never fetches, so run
    `git fetch origin <base>` first. It is refused when <base> is the default
    branch: state refused, disposition default_branch_base, exit 1. The JSON keys
    are unchanged and the exit mapping is unchanged; `disposition` may be
    `default_branch_base`.
    """
    synced = sync_changelog(worktree, base, union_conflict=union_conflict)
    payload = {
        "base": base,
        "base_sha": synced.base_sha,
        "head_sha": synced.head_sha,
        "state": synced.state.value,
        "disposition": synced.disposition,
        "conflicted_files": list(synced.conflicted_files),
        "inserted": list(synced.inserted),
        "detail": synced.detail,
    }
    click.echo(json.dumps(payload, indent=2))
    code = _SYNC_EXIT[synced.state]
    if code:
        raise click.exceptions.Exit(code)


#: ``cw worktree setup`` exit codes (#4389), by printed ``state``.
_SETUP_EXIT: dict[str, int] = {
    "ready": 0,
    "not_configured": 0,
    "failed": 1,
    "refused": 3,
}

_CW_CONTEXT = Path(".claude/cw-context.json")


def _rev_parse_path(flag: str, cwd: Path) -> Path | None:
    """The absolute path ``git rev-parse <flag>`` prints for *cwd*, else None."""
    try:
        printed = run_git(
            ["rev-parse", "--path-format=absolute", flag], cwd=cwd, capture_output=True
        )
    except OSError:  # *cwd* is missing, or git is
        return None
    if printed.returncode != 0:
        return None
    return Path(printed.stdout.strip()).resolve()


def _shared_venv(root: Path) -> str | None:
    """Why installing in *root* would write a venv other trees use, else None."""
    # Why: both would make every tree install into one venv, whose editable
    # install then imports another tree's source.
    if Path(os.environ.get("UV_PROJECT_ENVIRONMENT", "")).is_absolute():
        return "UV_PROJECT_ENVIRONMENT is absolute, so trees would share one venv"
    if (root / ".venv").is_symlink():
        return f"{root / '.venv'} is a symlink, so trees would share one venv"
    return None


def _setup_refusal(client: ClientConfig, root: Path | None) -> str | None:
    """Why the client's setup commands must not run in *root*, else None."""
    if root is None:
        return "the current directory is not in a git worktree"
    common_dir = _rev_parse_path("--git-common-dir", root)
    client_common_dir = _rev_parse_path("--git-common-dir", _git_dir(client))
    if common_dir is None or common_dir != client_common_dir:
        return f"{root} does not belong to client {client.name}'s repository"
    # Why: only the main working tree's git dir is the common dir; the client's
    # configured path may be a subdirectory or a linked worktree.
    if _rev_parse_path("--git-dir", root) in (None, common_dir):
        return f"{root} is, or cannot be told apart from, the main checkout"
    try:
        check_not_main_checkout(root, client)
    except WorktreeError as exc:
        return str(exc)
    if (root / _CW_CONTEXT).exists():
        return f"{root} holds {_CW_CONTEXT}: it is a session's shared worktree"
    return _shared_venv(root)


def _finish_setup(state: str, *, detail: str | None, recorded: bool) -> NoReturn:
    """Print one setup result and exit with its status."""
    payload = {"state": state, "detail": detail, "recorded": recorded}
    click.echo(json.dumps(payload, indent=2))
    raise click.exceptions.Exit(_SETUP_EXIT[state])


def _print_setup_status(client: str, worktree: str) -> None:
    latest = latest_setup(client, worktree)
    payload = {
        "state": latest.outcome if latest else "none",
        "exit_status": latest.exit_status if latest else None,
        "detail": latest.detail if latest else None,
    }
    click.echo(json.dumps(payload, indent=2))


@worktree_group.command(name="setup")
@click.option(
    "--client",
    "-c",
    "client_name",
    required=True,
    shell_complete=_complete_client,
    help="Client whose worktree_setup commands run.",
)
@click.option(
    "--status",
    is_flag=True,
    default=False,
    help="Run nothing; print the latest recorded outcome for this worktree.",
)
@handle_errors
def worktree_setup(client_name: str, status: bool) -> None:
    """Run the client's worktree_setup commands in the current worktree.

    For an agent's own isolation worktree; dispatch prepares ticket worktrees
    itself. The commands run once per worktree, at its root, until the list
    changes; their output goes to .cw/worktree-setup.log and is never printed.

    Prints JSON with state, detail and recorded. Exit 0: ready (the commands ran,
    or had already run here) or not_configured (the client declares none, nothing
    happened). Exit 1: failed. Exit 3: refused, no command ran: not a git
    worktree, not this client's repository, its main checkout, a session's shared
    worktree, or a venv that trees would share.

    Each run is recorded as worktree.setup events. --status prints the latest
    one's state (started, ready, failed or none), exit_status and detail, and
    exits 0; a refusal is recorded as failed with exit_status 3.
    """
    client = get_client(client_name)
    root = _rev_parse_path("--show-toplevel", Path.cwd())
    worktree = str(root or Path.cwd())
    if status:
        _print_setup_status(client.name, worktree)
        return
    if not client.worktree_setup:
        _finish_setup("not_configured", detail=None, recorded=False)
    refusal = _setup_refusal(client, root)
    if root is None or refusal is not None:
        code = _SETUP_EXIT["refused"]
        recorded = record_setup(
            client.name, worktree, "failed", exit_status=code, detail=refusal
        )
        _finish_setup("refused", detail=refusal, recorded=recorded)
    record_setup(client.name, worktree, "started")
    env = {k: v for k, v in git_clean_env().items() if k != "VIRTUAL_ENV"}
    setup = prepare_worktree(
        client.worktree_setup, root, label=f"{client.name}/{root.name}", env=env
    )
    state: Literal["ready", "failed"] = "failed" if setup.failure else "ready"
    recorded = record_setup(
        client.name,
        worktree,
        state,
        exit_status=_SETUP_EXIT[state],
        detail=setup.failure,
    )
    _finish_setup(state, detail=setup.failure, recorded=recorded)
