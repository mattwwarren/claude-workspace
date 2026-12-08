"""``cw usage-report``: per-model, per-stage token spend over recorded usage (#3551)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import click

from cw.cli._base import handle_errors, main, parse_iso_before
from cw.config import load_state
from cw.exceptions import CwError
from cw.session_retention import archive_file_count_since
from cw.usage_report import (
    build_usage_report,
    format_report,
    report_to_json,
    resolve_window,
    select_sessions,
)

__all__ = ["usage_report"]

_ARCHIVE_NOTICE = (
    "{count} archived session files may hold in-window sessions; not read"
    " (see sessions.<date>.json)"
)


@main.command("usage-report")
@click.option(
    "--days",
    type=click.IntRange(min=1),
    default=None,
    help="Look back this many days (default 7). Not valid with --since.",
)
@click.option(
    "--since",
    default=None,
    help="Window start, ISO 8601 (a date alone works; no timezone means UTC).",
)
@click.option(
    "--until",
    default=None,
    help="Window end, exclusive, ISO 8601 (default: now).",
)
@click.option(
    "--include-identifiers",
    is_flag=True,
    help=(
        "Add per-client and per-ticket sections and show raw model strings"
        " (path-like ones, containing / or \\ or starting with ~ or ., stay"
        " merged into other). Never adds paths, branches or session names."
    ),
)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON instead of text.")
@handle_errors
def usage_report(
    days: int | None,
    since: str | None,
    until: str | None,
    include_identifiers: bool,
    as_json: bool,
) -> None:
    """Report token spend by model and by stage over recorded usage.

    Sums the usage recorded on each session in the window (placed by its
    completion time, else its start time). Dollars are shown per model only,
    and only where a price was configured: no price is never shown as zero.
    A session whose usage is unavailable or unknown is counted, never summed
    as zero. The token tables leave out subagent spend. The pipeline stage
    cost section includes it, in input-token equivalents (not dollars) over
    Claude transcript records only, with start-context carry share, subagent
    share and sessions per ticket per stage.

    The default output carries no client, ticket, session, branch or path. Pass
    --include-identifiers to add per-client and per-ticket sections.

    Read-only: reads the live session state, writes nothing. Archived session
    files are counted in a notice, not read.
    """
    if days is not None and since is not None:
        msg = "--days cannot be combined with --since."
        raise click.UsageError(msg)
    since_ts = parse_iso_before(since, flag="--since") if since is not None else None
    until_ts = parse_iso_before(until, flag="--until") if until is not None else None
    window = resolve_window(
        now=datetime.now(UTC), days=days, since=since_ts, until=until_ts
    )
    try:
        state = load_state()
        archived = archive_file_count_since(window.start)
    except (OSError, ValueError) as exc:
        msg = f"cannot read cw state ({type(exc).__name__})"
        raise CwError(msg) from exc
    report = build_usage_report(
        select_sessions(state.sessions, window),
        window,
        include_identifiers=include_identifiers,
        archived_files_not_shown=archived,
    )
    if archived:
        click.echo(_ARCHIVE_NOTICE.format(count=archived), err=True)
    if as_json:
        click.echo(json.dumps(report_to_json(report), indent=2))
    else:
        click.echo(format_report(report))
