"""``cw plan-comment``: print a codex PLAN ticket comment (#4601).

Two callers, one renderer (:mod:`cw.codex_plan._post`):

- A PLAN turn, in its worktree, prints the comment for the draft and the
  questions file it has just written, and posts it with ``cw post-comment``.
- ``--decision-park``: an orchestrator session, anywhere, prints the open
  decision park the findings ledger holds. No turn authors that park and cw posts
  nothing, so without this its questions would never reach the ticket.

The command writes no file and posts nothing. Its stdout is the comment and
nothing else, so it can be redirected into a body file.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import click

from cw._hook_context import _read_cw_context
from cw.cli._base import handle_errors, main
from cw.cli._context_client import resolve_context_client
from cw.codex_plan import CommentNotes, compose_plan_post, draft_body
from cw.codex_plan._post import render_park_comment
from cw.codex_plan._tracker import observe_tracker
from cw.gh import agent_marked_body
from cw.plan_fingerprint import (
    PLAN_DRAFT_RELATIVE_PATH,
    compute_plan_draft_fingerprint,
)
from cw.plan_ledger import current_ledger, open_decisions
from cw.plan_questions import PlanQuestionsError, read_plan_questions
from cw.plan_review import decision_items
from cw.posted_comments import claim_hold, claimed_ids
from cw.ticket_snapshot import context_for_client, read_for_stage
from cw.ticket_snapshot._record import current_row
from cw.worktree import resolve_task_worktree

if TYPE_CHECKING:
    from cw.models import ClientConfig, TicketTask

__all__ = ["plan_comment"]

_HELP = "Print a codex PLAN ticket comment for the caller to post."


def _read_draft(worktree: Path) -> str:
    """The draft's text; a missing, unreadable or empty one is an error."""
    path = worktree / PLAN_DRAFT_RELATIVE_PATH
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"no readable plan draft at {path} ({type(exc).__name__})"
        raise click.ClickException(msg) from exc
    if not draft_body(text).strip():
        msg = f"the plan draft at {path} is empty"
        raise click.ClickException(msg)
    return text


def _notes(cfg: ClientConfig, row: TicketTask | None, cwd: Path) -> CommentNotes:
    """What the comment says about the ticket body's own resolutions."""
    if row is None:
        return CommentNotes()
    observation = observe_tracker(
        read_for_stage(row, "plan"),
        context_for_client(cfg, cwd, resolve_login=False),
        claimed_ids=claimed_ids(row),
        claim_hold=claim_hold(row),
    )
    return CommentNotes(body_association_unknown=observation.body_association_unknown)


def _turn_comment(
    cfg: ClientConfig, ticket: str, row: TicketTask | None, *, plan_only: bool
) -> str:
    """The comment for the draft and the questions in the current directory."""
    cwd = Path.cwd()
    draft = _read_draft(cwd)
    try:
        questions = read_plan_questions(cwd)
    except PlanQuestionsError as exc:
        raise click.ClickException(str(exc)) from exc
    return compose_plan_post(
        ticket_id=ticket,
        client_name=cfg.name,
        draft_text=draft,
        questions=questions,
        row=row,
        plan_only=plan_only,
        comments=_notes(cfg, row, cwd),
    )


def _decision_park_comment(
    cfg: ClientConfig, ticket: str, row: TicketTask | None
) -> str:
    """The ledger's decision park, numbered as its item ids are."""
    if row is None:
        msg = f"no dev-queue row for {ticket} in client {cfg.name}"
        raise click.ClickException(msg)
    ledger = current_ledger(cfg, ticket)
    park = ledger.decision_park
    still_open = {record.id for record in open_decisions(ledger)}
    if park is None or not still_open.intersection(park.finding_ids):
        msg = f"{ticket} has no open decision park"
        raise click.ClickException(msg)
    # Every item, answered ones included: the numbers are positional.
    records = {r.id: r for r in (*ledger.findings, *ledger.carried_obligations)}
    missing = [finding for finding in park.finding_ids if finding not in records]
    if missing:
        msg = f"the decision park names findings the ledger lacks: {', '.join(missing)}"
        raise click.ClickException(msg)
    worktree = resolve_task_worktree(row, cfg)
    if worktree is None:
        msg = f"no worktree found for {ticket}, so no {PLAN_DRAFT_RELATIVE_PATH}"
        raise click.ClickException(msg)
    body = draft_body(_read_draft(worktree))
    return render_park_comment(
        ticket_id=ticket,
        client_name=cfg.name,
        ambiguities=decision_items([records[f] for f in park.finding_ids]),
        premises=[],
        tier=None,
        fingerprint=compute_plan_draft_fingerprint(body),
        approved_fingerprint=None,
        draft_body=body,
        decision_ordinal=park.ordinal,
    )


@main.command(name="plan-comment", help=_HELP)
@click.argument("ticket")
@click.option(
    "-c",
    "--client",
    "client_name",
    default=None,
    help="Client whose tracker TICKET lives in (default: cw-context.json).",
)
@click.option(
    "--plan-only",
    is_flag=True,
    help="Print the draft plan post even when questions are listed.",
)
@click.option(
    "--decision-park",
    is_flag=True,
    help="Print the ledger's open decision park for an orchestrator session to post.",
)
@handle_errors
def plan_comment(
    ticket: str, client_name: str | None, plan_only: bool, decision_park: bool
) -> None:
    if plan_only and decision_park:
        msg = "--plan-only and --decision-park cannot be used together"
        raise click.UsageError(msg)
    cfg = resolve_context_client(client_name, _read_cw_context(str(Path.cwd())))
    row = current_row(ticket, cfg.name)
    text = (
        _decision_park_comment(cfg, ticket, row)
        if decision_park
        else _turn_comment(cfg, ticket, row, plan_only=plan_only)
    )
    click.echo(agent_marked_body(text))
