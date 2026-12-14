"""Deterministic bookkeeping for the Claude-native review workspace."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import click

from cw.cli._base import handle_errors
from cw.cli.review._group import review
from cw.exceptions import CwError
from cw.review_findings import ReviewerRunFailure
from cw.review_park_findings import clear_park_findings
from cw.review_retry import frame_missing_detail, reprompt_preamble
from cw.review_workspace import (
    WorkspaceResult,
    finish_workspace,
    initialize_workspace,
    reconcile_workspace,
    record_document,
    record_failure,
    record_reprompt,
    recover_workspace,
)

if TYPE_CHECKING:
    from typing import TextIO

# A repeat re-prompt grant for a role is refused with this exit code (#3096).
EXIT_REPROMPT_REFUSED = 3


@review.group(name="workspace")
def workspace() -> None:
    """Initialize, reconcile, and persist a review workspace."""


def _result_payload(result: WorkspaceResult) -> dict[str, object]:
    return {
        "action": result.action,
        **({"retry_brief": result.retry_brief} if result.retry_brief else {}),
        "ticket": result.ticket,
        "round_id": result.round_id,
        "pending_roles": list(result.pending_roles),
        "completed_roles": list(result.completed_roles),
        "failed_reviewers": [
            failure.model_dump(mode="json") for failure in result.failed_reviewers
        ],
    }


def _emit(result: WorkspaceResult | None) -> None:
    if result is None:
        click.echo(json.dumps({"recovered": True}))
        return
    click.echo(json.dumps(_result_payload(result), indent=2))


@workspace.command(name="init")
@click.option("--ticket", required=True)
@click.option("--round-id", required=True)
@click.option(
    "--client",
    "-c",
    help="Bind loop returns to the client and review inputs for recovery.",
)
@click.option("--role", "roles", multiple=True, required=True)
@click.option(
    "--worktree",
    type=click.Path(path_type=Path, file_okay=False),
    default=Path(),
    show_default=True,
)
@handle_errors
def init_workspace(
    ticket: str,
    round_id: str,
    roles: tuple[str, ...],
    worktree: Path,
    client: str | None,
) -> None:
    """Initialize a new round or resume its persisted roster.

    Also drops any saved park findings (#3762): a fresh review attempt
    supersedes the previous park's record. The clear runs after
    ``initialize_workspace`` returns (outside its lock), on a started, resumed
    or recovered result alike, and never when that call raises.
    """
    result = initialize_workspace(
        worktree, ticket=ticket, round_id=round_id, roles=roles, client=client
    )
    clear_park_findings(worktree, ticket_id=ticket)
    _emit(result)


@workspace.command(name="reconcile")
@click.option(
    "--claim-retry",
    is_flag=True,
    help="Claim an authorized retry once before launching its role.",
)
@click.option("--client", "-c")
@click.option("--ticket")
@click.option("--round-id")
@click.option(
    "--worktree",
    type=click.Path(path_type=Path, file_okay=False),
    default=Path(),
    show_default=True,
)
@handle_errors
def reconcile(
    worktree: Path,
    claim_retry: bool,
    client: str | None,
    ticket: str | None,
    round_id: str | None,
) -> None:
    """Reconcile role states with findings artifacts and failures."""
    if claim_retry and client and ticket and round_id:
        _emit(reconcile_workspace(worktree, claim_retry=(client, ticket, round_id)))
    elif claim_retry or client or ticket or round_id:
        msg = "pass --claim-retry, --client, --ticket and --round-id together"
        raise click.UsageError(msg)
    else:
        _emit(reconcile_workspace(worktree))


@workspace.command(name="record-document")
@click.argument("role")
@click.argument("document", type=click.File("r"))
@click.option(
    "--worktree",
    type=click.Path(path_type=Path, file_okay=False),
    default=Path(),
    show_default=True,
)
@handle_errors
def record_document_command(role: str, document: TextIO, worktree: Path) -> None:
    """Validate and persist a reviewer document from FILE or stdin (-)."""
    content = document.read()
    _refuse_engine_findings(content)
    _emit(record_document(worktree, role=role, content=content))


_ENGINE_SOURCE_REFUSAL = (
    "record-document refuses engine-sourced findings (source: engine); only "
    "`cw review engine record` may record a repo review engine round (#3039)"
)


def _refuse_engine_findings(content: str) -> None:
    """Refuse a document carrying an engine finding. Malformed JSON passes through.

    A malformed document is left to ``record_document`` to reject with its own
    message, so this guard never changes that error.
    """
    try:
        payload = json.loads(content)
    except ValueError:
        return
    findings = payload.get("findings") if isinstance(payload, dict) else None
    if not isinstance(findings, list):
        return
    if any(
        isinstance(item, dict) and item.get("source") == "engine" for item in findings
    ):
        raise CwError(_ENGINE_SOURCE_REFUSAL)


_HANDBACK_HELP = "The frameless return arrived as a subagent hand-back."


@workspace.command(name="record-failure")
@click.argument("role")
@click.option("--reason", required=True)
@click.option("--detail", default="")
@click.option("--handback", is_flag=True, help=_HANDBACK_HELP)
@click.option(
    "--worktree",
    type=click.Path(path_type=Path, file_okay=False),
    default=Path(),
    show_default=True,
)
@handle_errors
def record_failure_command(
    role: str, reason: str, detail: str, handback: bool, worktree: Path
) -> None:
    """Persist a failed reviewer return and its friction note."""
    if handback and reason != "unparseable_response":
        msg = "--handback applies only to --reason unparseable_response"
        raise click.UsageError(msg)
    _emit(
        record_failure(
            worktree,
            role=role,
            failure=ReviewerRunFailure(
                role=role,
                reason=reason,
                detail=frame_missing_detail(detail, handback=handback),
            ),
        )
    )


@workspace.command(name="record-reprompt")
@click.argument("role")
@click.option("--handback", is_flag=True, help=_HANDBACK_HELP)
@click.option(
    "--worktree",
    type=click.Path(path_type=Path, file_okay=False),
    default=Path(),
    show_default=True,
)
@handle_errors
def record_reprompt_command(role: str, handback: bool, worktree: Path) -> None:
    """Grant ROLE its one frame-missing re-prompt; exit 3 on a repeat (#3096)."""
    result, granted = record_reprompt(worktree, role=role)
    payload = _result_payload(result)
    payload["reprompt"] = "granted" if granted else "refused"
    if granted:
        payload["reprompt_preamble"] = reprompt_preamble(role, handback=handback)
    click.echo(json.dumps(payload, indent=2))
    if not granted:
        raise click.exceptions.Exit(EXIT_REPROMPT_REFUSED)


@workspace.command(name="finish")
@click.option("--status", type=click.Choice(["completed", "failed"]), required=True)
@click.option(
    "--worktree",
    type=click.Path(path_type=Path, file_okay=False),
    default=Path(),
    show_default=True,
)
@handle_errors
def finish(status: Literal["completed", "failed"], worktree: Path) -> None:
    """Mark the round terminal after all reviewers have returned."""
    _emit(finish_workspace(worktree, status=status))


@workspace.command(name="recover")
@click.option(
    "--worktree",
    type=click.Path(path_type=Path, file_okay=False),
    default=Path(),
    show_default=True,
)
@handle_errors
def recover(worktree: Path) -> None:
    """Recover an interrupted archive or staging promotion."""
    recover_workspace(worktree)
    _emit(None)
