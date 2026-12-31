"""The codex FINALIZE turn: describe the pull request and post its link (#4604).

cw has already created the pull request with a placeholder description, so the
turn's prompt names it. The session reads the ticket itself, writes the title, the
description and (on an overridden run) the override section to fixed files under
``.cw/``, posts one comment with the PR link and answers with a report.
:func:`describe` launches that turn, records what it posted and turns its files
into the text Step 4d writes. It never edits the PR.

What the session posted is recorded whatever happens to the turn: a failed or
refused turn's comment is on the ticket all the same.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final, Literal

from cw.auto_dev_result.parse import BLOCKER_REASON_VALIDATION_FAILED
from cw.auto_dev_result.schema._vocab import PLAN_MISSING_CONTEXT_BLOCKER_REASON
from cw.bindings_block import bindings_block_for, tickets_on_github
from cw.codex_finalize._prompt import (
    BODY_RELATIVE,
    FINALIZE_DOCS,
    OVERRIDE_RELATIVE,
    TITLE_RELATIVE,
    read_artifact,
    render_finalize_posting,
    render_finalize_prompt,
)
from cw.codex_plan._prompt import command_docs_root
from cw.codex_post_commands import release_lines
from cw.codex_review import _classify_turn_failure
from cw.contract_manifest import RenderError
from cw.dev_queue.pr_link import record_pr_link_posted
from cw.exceptions import CwError
from cw.models import Stage
from cw.models.bindings import Harness
from cw.posted_comments import claimed_ids
from cw.read_only_guard import ReadOnlyTurnRefusedError
from cw.stage_verification.finalize_pr import strip_cw_regions
from cw.stage_verification.finalize_result import (
    FinalizeBlock,
    FinalizeTurnDocument,
    compose_pr_title,
    parse_finalize_turn,
    without_pending_marker,
)
from cw.stage_verification.finalize_review_artifacts import PrText
from cw.stage_verification.posted_text import redact_and_cap
from cw.ticket_snapshot import ingest_pending

if TYPE_CHECKING:
    from pathlib import Path

    from cw.codex_finalize._run import _Run, _State
    from cw.codex_runner import CodexRunResult
    from cw.stage_verification.finalize_pr import BoundPr

_log = logging.getLogger(__name__)

#: Friction when the session posted the link but the row could not record it: the
#: next FINALIZE turn on this PR may then post it again.
PR_LINK_RECORD_FAILED: Final = "pr_link_record_failed"

_PostSkip = Literal["free_text", "already_posted"]


def _post_skip(run: _Run, bound: BoundPr) -> _PostSkip | None:
    """Why the turn has no link to post, or ``None`` when one is due."""
    if run.task.plan_source == "free_text":
        return "free_text"
    if run.task.pr_link_posted_url == bound.url:
        return "already_posted"
    return None


def note_link_not_posted(run: _Run, bound: BoundPr, reason: str) -> None:
    """Report *reason* when the link is due and this run has no turn to post it."""
    if _post_skip(run, bound) is None:
        run.posts.add([], reason)


def _turn_failure(run: CodexRunResult) -> FinalizeBlock | None:
    """A failed launch: usage limit, model capacity (both retryable) or error.

    Classified by the shared :func:`~cw.codex_review._classify_turn_failure`,
    which carries codex's message into the details (#4171).
    """
    failed = _classify_turn_failure(run, label="FINALIZE")
    if failed is None:
        return None
    return FinalizeBlock(
        failed.reason, failed.details, retry_eligible=failed.retry_eligible
    )


def _branch_facts(state: _State) -> str:
    git = state.facts.git
    commits = "\n".join(f"- {sha}" for sha in git["commits"]) or "- (none)"
    return (
        f"branch: {state.branch}\n"
        f"fork_point: {git['fork_point'] or '(unresolved)'}\n"
        f"head: {state.head}\n"
        f"files changed: {git['files']}\n"
        f"lines changed: {git['lines_actual']}\n"
        f"commits (newest first):\n{commits}"
    )


def _prompt(run: _Run, state: _State, bound: BoundPr, docs_root: Path) -> str:
    """The turn's prompt; raises :class:`RenderError`."""
    ticket_id = run.task.ticket_id
    posting = render_finalize_posting(
        ticket_id=ticket_id,
        client_name=run.client.name,
        pr_url=bound.url,
        github=tickets_on_github(run.client),
        releases=release_lines(run.task.gate_releases, from_stage=Stage.REVIEW),
        skip=_post_skip(run, bound),
    )
    return render_finalize_prompt(
        ticket_id=ticket_id,
        docs_root=docs_root,
        worktree=run.worktree,
        pr_url=bound.url,
        branch_facts=_branch_facts(state),
        override_json=state.override_json,
        claimed_ids=claimed_ids(run.task),
        posting=posting,
        bindings_block=bindings_block_for(
            run.client, Harness.CODEX, ticket_id, stage=Stage.FINALIZE
        ),
    )


def _record_link(run: _Run, bound: BoundPr) -> None:
    """Record the posted link on the row, best-effort: a post never blocks."""
    try:
        record_pr_link_posted(run.task.ticket_id, run.task.client, bound.url)
    except (CwError, OSError, ValueError):
        _log.warning(
            "codex finalize: posted PR link not recorded ticket=%s pr=%s",
            run.task.ticket_id,
            bound.number,
            exc_info=True,
        )
        run.posts.note(PR_LINK_RECORD_FAILED)


def _record_report(
    run: _Run, bound: BoundPr, document: FinalizeTurnDocument, *, completed: bool
) -> None:
    """Keep what the turn says it posted; only a *completed* turn owed a post."""
    ids, failure = document.posted_comment_ids, document.post_failure_reason
    due = _post_skip(run, bound) is None
    run.posts.report(ids, failure, label="FINALIZE", expected=due and completed)
    if due and ids and document.blocker is None:
        _record_link(run, bound)


def _accept(
    run: _Run, state: _State, document: FinalizeTurnDocument, *, apply_text: bool
) -> FinalizeBlock | None:
    """Take the turn's files, or the block its report or their absence means."""
    if document.blocker is not None:
        details = redact_and_cap(document.blocker.details)
        return FinalizeBlock(document.blocker.reason, details)
    if document.status == "blocked":
        return FinalizeBlock(
            BLOCKER_REASON_VALIDATION_FAILED,
            "the FINALIZE turn answered status blocked with no blocker",
        )
    title = read_artifact(run.worktree, TITLE_RELATIVE)
    if title is None:
        return FinalizeBlock(
            BLOCKER_REASON_VALIDATION_FAILED,
            f"the FINALIZE turn left {TITLE_RELATIVE.as_posix()} missing, "
            "unreadable or blank",
        )
    written = read_artifact(run.worktree, BODY_RELATIVE) or ""
    body = strip_cw_regions(without_pending_marker(written)).strip()
    if not body:
        return FinalizeBlock(
            BLOCKER_REASON_VALIDATION_FAILED,
            f"the FINALIZE turn left {BODY_RELATIVE.as_posix()} missing, "
            "unreadable or without description text",
        )
    if apply_text:
        state.description = PrText(compose_pr_title(title, run.task.ticket_id), body)
    if state.override_json is not None:
        section = read_artifact(run.worktree, OVERRIDE_RELATIVE)
        state.override_section = section or state.override_json
    return None


def describe(
    run: _Run, state: _State, bound: BoundPr, scratch: Path, *, apply_text: bool
) -> FinalizeBlock | None:
    """Run the one FINALIZE turn for *bound*; ``None`` when its text is usable.

    *apply_text* is false on an overridden run whose PR is already described: the
    turn's title and description are checked and then dropped.
    """
    docs_root = command_docs_root(FINALIZE_DOCS)
    if docs_root is None:
        return FinalizeBlock(
            PLAN_MISSING_CONTEXT_BLOCKER_REASON,
            "cw's command-doc tree (packaged cw/data/commands or the cw source "
            "checkout's .claude/commands) is not available",
        )
    for relative in (TITLE_RELATIVE, BODY_RELATIVE, OVERRIDE_RELATIVE):
        # A file an earlier turn left would read as this turn's text.
        (run.worktree / relative).unlink(missing_ok=True)
    try:
        prompt = _prompt(run, state, bound, docs_root)
    except RenderError as exc:
        return FinalizeBlock(
            PLAN_MISSING_CONTEXT_BLOCKER_REASON, f"render failed: {exc}"
        )
    try:
        turn, refused = run.turn(prompt, scratch)
    except ReadOnlyTurnRefusedError as exc:
        # No turn to report on: the before-snapshot failed, or the launch did.
        return FinalizeBlock(exc.reason, exc.details, retry_eligible=False)
    ingest_pending(
        run.worktree,
        client=run.client,
        ticket_id=run.task.ticket_id,
        allow_fetch=True,
    )
    parsed = parse_finalize_turn(turn.output_file_content)
    failed = refused or _turn_failure(turn)
    if isinstance(parsed, FinalizeBlock):
        return failed or parsed
    completed = failed is None and parsed.blocker is None and parsed.status != "blocked"
    _record_report(run, bound, parsed, completed=completed)
    return failed or _accept(run, state, parsed, apply_text=apply_text)


__all__ = ["PR_LINK_RECORD_FAILED", "describe", "note_link_not_posted"]
