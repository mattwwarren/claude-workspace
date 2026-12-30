"""``cw dev-queue plan-ledger`` (RFC 0024 P8): the Claude-native plan lane.

Four thin wrappers over :mod:`cw.plan_review._service`, run by the
claude-native plan stage (Steps 1f.2 to 1f.4 and 1g of ``auto-dev-plan.md``):

- ``context`` prints what the parent appends to the Plan Reviewer's prompt;
- ``record`` records one station review and prints a ``LedgerVerdict``;
- ``revise`` records one revision and prints a ``ReviseReceipt``;
- ``close`` completes the lineage after the clean verdict and prints a
  ``CloseReceipt``.

Exit 0 prints one document on stdout. Any ``CwError`` (no row, an untrusted
or unwritable ledger, a refusal, an invalid input file) exits 1 with the
message on stderr and nothing on stdout. ``context`` and ``record`` also print
``plan ledger error class: <ClassName>`` on stderr, for an ``OSError`` too, and
the parent puts that class in its friction token (#4397). A ``context`` that
cannot read the ledger prints the quote verdicts and the output instructions
without the ledger block, reports the class line and exits 0: the reviewer
still runs, and ``record`` decides what the failure means.

``record``, ``revise`` and ``close`` write the ledger, so they refuse while
the dispatch loop is unsafe. Plan Reviewer
``record`` and ``revise`` emit `plan.ledger_recorded` best effort after commit. An
event failure never fails a ledger write.
"""

from __future__ import annotations

import functools
from pathlib import Path
from typing import TYPE_CHECKING

import click
from pydantic import ValidationError

from cw.cli._base import handle_errors
from cw.cli.dev_queue._group import dev_queue
from cw.cli.dev_queue._loop_warning import require_dispatch_loop_safe
from cw.config import get_client, load_effective_config
from cw.dev_queue import resolve_client
from cw.dev_queue.plan_station_evidence import reviewer_final_message
from cw.exceptions import CwError
from cw.plan_ledger import LedgerError
from cw.plan_review import QuoteVerdicts, RevisionDisputes, SoundnessInput
from cw.plan_review._service import (
    close_round,
    context_text,
    record_review,
    record_soundness,
    resolve_reviewer_output,
    revise_round,
    unledgered_context_text,
)
from cw.session_retention import find_session_by_id
from cw.ticket_snapshot._record import current_row

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic import BaseModel

    from cw.models import ClientConfig

_STATION_REVIEWER = "plan-reviewer"
_STATION_SOUNDNESS = "soundness"
_SUBJECT = "plan ledger"


def _echo_error_class(exc: Exception) -> None:
    """The stderr line the plan stage reads the failure's class from."""
    click.echo(f"plan ledger error class: {type(exc).__name__}", err=True)


def _report_error_class[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """Name a failure's class on stderr, then fail as ``handle_errors`` does.

    Also covers an ``OSError`` (a ``--comment-out`` that cannot be written),
    which ``handle_errors`` lets through as a traceback.
    """

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return fn(*args, **kwargs)
        except (CwError, OSError) as exc:
            _echo_error_class(exc)
            raise click.ClickException(str(exc)) from exc

    return wrapper


def _read(path: str, option: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"Cannot read {option} file {path}: {exc.__class__.__name__}"
        raise CwError(msg) from exc


def _loaded[M: BaseModel](model: type[M], path: str, option: str) -> M:
    try:
        return model.model_validate_json(_read(path, option))
    except ValidationError as exc:
        msg = f"Invalid {option} file {path}: {exc.error_count()} validation error(s)"
        raise CwError(msg) from exc


def _parsed[M: BaseModel](model: type[M], path: str | None, option: str) -> M | None:
    return None if path is None else _loaded(model, path, option)


def _client(ticket: str, client: str | None) -> ClientConfig:
    return get_client(resolve_client(ticket, load_effective_config(), client))


def _record_message(cfg: ClientConfig, ticket: str, plan_text: str) -> str | None:
    """The Plan Reviewer's final message from the row session's subagent record."""
    task = current_row(ticket, cfg.name)
    if task is None or task.session_id is None:
        return None
    session = find_session_by_id(task.session_id)
    if session is None:
        return None
    return reviewer_final_message(session, plan_text, since=session.started_at)


def _check_station_options(
    station: str,
    *,
    soundness_findings: str | None,
    reviewer_only: dict[str, object],
) -> None:
    if station == _STATION_SOUNDNESS:
        if soundness_findings is None:
            msg = "--station soundness requires --soundness-findings"
            raise click.UsageError(msg)
        given = sorted(
            name
            for name, value in reviewer_only.items()
            if value is not None and value is not False
        )
        if given:
            msg = f"{', '.join(given)} cannot be used with --station soundness"
            raise click.UsageError(msg)
    elif soundness_findings is not None:
        msg = "--soundness-findings requires --station soundness"
        raise click.UsageError(msg)


@dev_queue.group(
    name="plan-ledger",
    help="Record the claude-native plan lane's reviews on the findings ledger.",
)
def plan_ledger() -> None:
    """Group for the claude-native plan lane's ledger commands."""


_TICKET = click.argument("ticket")
_CLIENT = click.option("--client", "-c", default=None, help="Client that owns the row.")
_PLAN = click.option(
    "--plan",
    "plan_path",
    required=True,
    help="The working plan with its bookkeeping block, normally .cw/plan-draft.md.",
)
_QUOTES = click.option(
    "--quote-verdicts",
    default=None,
    help="The Step 1f.2a pre-pass JSON; omit only when the pre-pass is unavailable.",
)


@plan_ledger.command(name="context")
@_TICKET
@_CLIENT
@_PLAN
@_QUOTES
@handle_errors
@_report_error_class
def context_command(
    ticket: str, client: str | None, plan_path: str, quote_verdicts: str | None
) -> None:
    """Print the ledger block, the quote verdicts and the output instructions.

    With an unreadable ledger, the last two only, and the error class on stderr.
    """
    cfg = _client(ticket, client)
    verdicts = _parsed(QuoteVerdicts, quote_verdicts, "--quote-verdicts")
    plan_text = _read(plan_path, "--plan")
    try:
        text = context_text(cfg, ticket, plan_text, verdicts)
    except (LedgerError, OSError) as exc:
        _echo_error_class(exc)
        text = unledgered_context_text(verdicts)
    click.echo(text)


@plan_ledger.command(name="record")
@_TICKET
@_CLIENT
@_PLAN
@click.option(
    "--station",
    type=click.Choice([_STATION_REVIEWER, _STATION_SOUNDNESS]),
    default=_STATION_REVIEWER,
    show_default=True,
)
@click.option(
    "--reviewer-output",
    default=None,
    help="Fallback reviewer message, read only when the subagent record has none.",
)
@click.option("--soundness-findings", default=None, help="A SoundnessInput JSON file.")
@click.option("--advisory", is_flag=True, help="Record the advisory (non-gating) run.")
@_QUOTES
@click.option(
    "--park-comment", default=None, help="The newest park comment body on the ticket."
)
@click.option(
    "--comment-out", default=None, help="Write the verdict's comment here, if any."
)
@handle_errors
@_report_error_class
def record_command(
    ticket: str,
    client: str | None,
    plan_path: str,
    station: str,
    reviewer_output: str | None,
    soundness_findings: str | None,
    advisory: bool,
    quote_verdicts: str | None,
    park_comment: str | None,
    comment_out: str | None,
) -> None:
    """Record one station review and print its verdict as JSON."""
    _check_station_options(
        station,
        soundness_findings=soundness_findings,
        reviewer_only={
            "--advisory": advisory,
            "--quote-verdicts": quote_verdicts,
            "--park-comment": park_comment,
            "--reviewer-output": reviewer_output,
        },
    )
    cfg = _client(ticket, client)
    require_dispatch_loop_safe(subject=_SUBJECT)
    plan_text = _read(plan_path, "--plan")
    if soundness_findings is not None:
        soundness = _loaded(SoundnessInput, soundness_findings, "--soundness-findings")
        verdict = record_soundness(cfg, ticket, soundness)
    else:
        verdicts = _parsed(QuoteVerdicts, quote_verdicts, "--quote-verdicts")
        newest_park = (
            None if park_comment is None else _read(park_comment, "--park-comment")
        )
        record_message = _record_message(cfg, ticket, plan_text)
        file_message = (
            _read(reviewer_output, "--reviewer-output")
            if record_message is None and reviewer_output is not None
            else None
        )
        message, source = resolve_reviewer_output(record_message, file_message)
        verdict = record_review(
            cfg,
            ticket,
            plan_text=plan_text,
            message=message,
            source=source,
            quote_verdicts=verdicts,
            park_comment=newest_park,
            advisory=advisory,
        )
    if comment_out is not None and verdict.comment:
        Path(comment_out).write_text(verdict.comment, encoding="utf-8")
    click.echo(verdict.model_dump_json())


@plan_ledger.command(name="revise")
@_TICKET
@_CLIENT
@click.option("--disputes", default=None, help="A RevisionDisputes JSON file.")
@handle_errors
def revise_command(ticket: str, client: str | None, disputes: str | None) -> None:
    """Record one revision of the open blocking gaps; print the receipt."""
    cfg = _client(ticket, client)
    require_dispatch_loop_safe(subject=_SUBJECT)
    parsed = _parsed(RevisionDisputes, disputes, "--disputes")
    click.echo(revise_round(cfg, ticket, parsed).model_dump_json())


@plan_ledger.command(name="close")
@_TICKET
@_CLIENT
@handle_errors
def close_command(ticket: str, client: str | None) -> None:
    """Complete the lineage after the clean verdict and the post."""
    cfg = _client(ticket, client)
    require_dispatch_loop_safe(subject=_SUBJECT)
    click.echo(close_round(cfg, ticket).model_dump_json())
