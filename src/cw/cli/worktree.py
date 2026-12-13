"""Worktree management commands."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import click

from cw._text import redact
from cw._util import NO_CLIENTS_MSG
from cw.changelog_sync import SyncState, sync_changelog
from cw.cli._base import _complete_client, handle_errors, main
from cw.config import load_clients
from cw.exceptions import CwError
from cw.merge_probe import probe_default_merge
from cw.pr_hydrate import _resolve_repo_slug
from cw.worktree import _git_dir, effective_worktree_bases
from cw.worktree_gc import (
    GC_REMOVE_VERDICTS,
    GcVerdict,
    WorktreeGcReport,
    WorktreeGcResult,
    run_worktree_gc,
)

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
        " for the default branch; never fetches a branch."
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
    force-push). It changes nothing when merging origin/<base> would leave every
    released section as origin/<base> has it.

    Never fetches a branch: run `git fetch origin <base>` first, or a stale
    origin/<base> reads as clean. Before a merge, and only then, it fetches
    origin's release tags (best-effort), which the changelog-frozen hook needs
    after two or more release cuts. Prints JSON with base, base_sha, head_sha,
    state (clean, moved, conflict, refused, unavailable), disposition,
    conflicted_files, inserted and detail. Exit 0: clean (nothing to do) or
    moved (one merge commit made; head_sha is the new HEAD). Exit 1: conflict
    (origin/<base> does not merge cleanly) or refused (a changelog_* rebuild
    refusal; origin/<base> already an ancestor of HEAD while a released section
    still differs; a merge already in progress in the worktree; or
    dirty_worktree); nothing was changed either way, and only `state` tells them
    apart. Exit 3: unavailable (an unresolvable ref, a git error, git older than
    2.38); the worktree is left as it was.

    With --union-conflict (opt-in; non-default base only) the same command also
    makes one plain `git merge --no-ff` of `origin/<base>` when this branch and
    the base both added CHANGELOG.md bullets: GitHub reports such a PR DIRTY
    because its conflict check ignores the CHANGELOG.md union merge driver,
    although the local merge is clean. The merge keeps what git itself writes
    (no rebuild; a released section that would change still takes the rebuild
    above), then you push plainly. It never fetches a branch, so run
    `git fetch origin <base>` first. It is refused when <base> is the default
    branch: state refused, disposition default_branch_base, exit 1. The JSON keys
    are unchanged and the exit mapping is unchanged; `disposition` may be
    `default_branch_base`. On `unavailable`, `detail` carries the failing git
    command's output lines (for a pre-commit hook, the hook's own report) up to
    800 characters, redacted, with secret-looking lines withheld.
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
        # The claude-native path posts from this JSON, so redact every detail
        # here. Codex calls sync_changelog directly: a failing hook's report
        # (#4070) is already scrubbed there, before it is capped.
        "detail": redact(synced.detail),
    }
    click.echo(json.dumps(payload, indent=2))
    code = _SYNC_EXIT[synced.state]
    if code:
        raise click.exceptions.Exit(code)
