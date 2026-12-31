"""``cw usage-report``: per-model, per-stage token spend over recorded usage (#3551)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import click

from cw.cli._base import handle_errors, main, parse_iso_before
from cw.config import load_state
from cw.event_archive_retention import read_event_history
from cw.exceptions import CwError
from cw.orchestrator_rollout import read_orchestrator_rollout
from cw.session_retention import archive_file_count_since
from cw.usage_flow import build_flow_report
from cw.usage_flow_baseline import compare_to_baseline, load_baseline
from cw.usage_report import (
    UsageWindow,
    build_usage_report,
    format_report,
    report_to_json,
    resolve_window,
    select_dispatched_sessions,
    select_sessions,
)

if TYPE_CHECKING:
    from cw.models import CwState, Session
    from cw.usage_flow import FlowReport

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
@click.option(
    "--client",
    "-c",
    "clients",
    multiple=True,
    help=(
        "Limit the whole report to this client (repeatable; default: every"
        " client). Filtering adds no client name to the output."
    ),
)
@click.option(
    "--flow",
    is_flag=True,
    help=(
        "Add per-ticket flow counts and per-accepted-plan token spend. Also"
        " reads the event inbox and its dated archives. Prints one row per"
        " ticket, labelled T01, T02, ..., even without --include-identifiers."
        " A figure with no record is unknown, never zero."
    ),
)
@click.option(
    "--flow-baseline",
    type=click.Path(dir_okay=False, path_type=Path),
    help=(
        "Compare with a saved baseline: the file written by --flow --json, or its"
        " flow object alone. Needs --flow."
    ),
)
@click.option(
    "--orchestrator-rollout",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help=(
        "Codex rollout file of the orchestrator session, read for human reply"
        " counts and orchestrator tokens. Needs --flow. Only counts and token"
        " totals are reported, never message text or the path."
    ),
)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON instead of text.")
@handle_errors
def usage_report(
    days: int | None,
    since: str | None,
    until: str | None,
    include_identifiers: bool,
    clients: tuple[str, ...],
    flow: bool,
    flow_baseline: Path | None,
    orchestrator_rollout: Path | None,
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

    With --json, by_cw_version and by_effort group every session in the window
    by cw version and by effort level, with token totals; a null key is unknown.

    --flow adds one row per ticket, even without --include-identifiers. Rows are
    labelled T01, T02, ... in first-dispatch order and hold counts, token totals
    and registered reason names only: no client, ticket id, session, path, actor,
    message text or finding text. The labels hide names, not activity: someone
    who knows the order tickets were dispatched in can match a row to its ticket.

    --flow-baseline compares per-accepted-plan spend, accepted plans and
    regressions with the file a --flow --json run wrote, or its flow object
    alone. Lower bounds have no spend delta.

    Read-only: reads the live session state and writes no cw state. With --flow it
    also reads the event inbox (holding the inbox lock while reading, which
    creates the lock file if missing), the dated event archives and, when
    --orchestrator-rollout is given, that codex rollout file. Archived session
    files are counted in a notice, not read.
    """
    if days is not None and since is not None:
        msg = "--days cannot be combined with --since."
        raise click.UsageError(msg)
    if flow_baseline is not None and not flow:
        msg = "--flow-baseline needs --flow."
        raise click.UsageError(msg)
    if orchestrator_rollout is not None and not flow:
        msg = "--orchestrator-rollout needs --flow."
        raise click.UsageError(msg)
    since_ts = parse_iso_before(since, flag="--since") if since is not None else None
    until_ts = parse_iso_before(until, flag="--until") if until is not None else None
    window = resolve_window(
        now=datetime.now(UTC), days=days, since=since_ts, until=until_ts
    )
    baseline = load_baseline(flow_baseline) if flow_baseline is not None else None
    try:
        state = load_state()
        archived = archive_file_count_since(window.start)
        sessions = [s for s in state.sessions if not clients or s.client in clients]
        selected = select_sessions(sessions, window)
        flow_report = (
            _flow_report(
                state, sessions, selected, window, clients, orchestrator_rollout
            )
            if flow
            else None
        )
    except (OSError, ValueError) as exc:
        msg = f"cannot read cw state ({type(exc).__name__})"
        raise CwError(msg) from exc
    if baseline is not None and flow_report is not None:
        flow_report = replace(
            flow_report, comparison=compare_to_baseline(flow_report, baseline)
        )
    report = build_usage_report(
        selected,
        window,
        include_identifiers=include_identifiers,
        archived_files_not_shown=archived,
        flow=flow_report,
    )
    if archived:
        click.echo(_ARCHIVE_NOTICE.format(count=archived), err=True)
    if as_json:
        click.echo(json.dumps(report_to_json(report), indent=2))
    else:
        click.echo(format_report(report))


def _flow_report(
    state: CwState,
    sessions: list[Session],
    selected: list[Session],
    window: UsageWindow,
    clients: tuple[str, ...],
    rollout: Path | None,
) -> FlowReport:
    """Read the event history (and the rollout) and fold the flow section.

    The usage set is the selected sessions that have completed. Every session
    id in the loaded state is known, so a spawn of a session that started
    before the window is not reported missing.
    """
    history = read_event_history(
        since=window.start,
        until=window.end,
        client_names=frozenset(clients) if clients else None,
    )
    orchestrator = (
        read_orchestrator_rollout(rollout, since=window.start, until=window.end)
        if rollout is not None
        else None
    )
    return build_flow_report(
        completed=[s for s in selected if s.completed_at is not None],
        dispatched=select_dispatched_sessions(sessions, window),
        known_session_ids=frozenset(s.id for s in state.sessions),
        history=history,
        window_start=window.start,
        window_end=window.end,
        orchestrator=orchestrator,
    )
