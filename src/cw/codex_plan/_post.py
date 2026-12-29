"""Post the codex PLAN comment after the result persists (#3060 R9).

A completing exit posts the stamped ``.cw/plan.md`` (both sign-off markers on
its first lines) as the plan of record; a park exit posts the consolidated
park comment (:func:`render_park_comment`), never the draft as a plan of
record. A capped or stub-blocked round posts the park comment too (it is the
consolidated park, #3464); any other blocked exit and ``no_op`` post nothing.

The post itself is the shared best-effort stage post in
:mod:`cw.codex_stage_post` (#3062), with ``kind: "plan"``: a refusal or an
unconfirmed post is an event, never a row hold, and ``.cw/plan.md`` (or
``.cw/plan-draft.md``) is the durable copy.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from cw.auto_dev_result import SCOPE_TIER_LARGE
from cw.codex_plan._approval import APPROVAL_LINE
from cw.codex_stage_post import post_stage_comment
from cw.plan_review import decision_park_heading

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from cw.auto_dev_result import AutoDevResult
    from cw.models import ClientConfig, TicketTask

__all__ = [
    "ASSOCIATION_UNKNOWN_HINT",
    "PARK_HEADER",
    "PLAN_COMMENT_KIND",
    "CommentNotes",
    "PlanCommentKind",
    "post_plan_comment",
    "render_park_comment",
]

#: The verdict-comment event kind used by the codex PLAN lane.
PLAN_COMMENT_KIND: Final = "plan"

PARK_HEADER: Final = "## Pending Verification Scan"

#: Why a resolutions comment or body with no recorded author association failed.
ASSOCIATION_UNKNOWN_HINT: Final = (
    "no author association recorded: the lookup may have failed, or check that "
    "tracking.primary.system is github-issues"
)


def _item_lines(number: int, item: dict[str, Any], lead_keys: Sequence[str]) -> str:
    lead = next(
        (str(item[key]) for key in lead_keys if isinstance(item.get(key), str)),
        "(no text)",
    )
    lines = [f"{number}. {lead}"]
    lines.extend(
        f"   - {key}: {value}"
        for key, value in item.items()
        if key not in lead_keys and value not in (None, "", [], {})
    )
    return "\n".join(lines)


def _scan_items(result: AutoDevResult) -> str:
    items = [
        _item_lines(i, a, ("question",)) for i, a in enumerate(result.ambiguities, 1)
    ]
    offset = len(items)
    items.extend(
        _item_lines(offset + i, p, ("claim", "premise"))
        for i, p in enumerate(result.premises, 1)
    )
    return "\n".join(items) if items else "No open ambiguities or premises."


@dataclass(frozen=True)
class CommentNotes:
    """What the park text says a ticket comment can do on this ticket.

    *comments_need_snapshot* is true off GitHub, where only a comment cw's
    snapshot binds closes an item. *comment_path* is false when no comment can
    approve (no ``operator_ids``); *unbound_reason* says why a token comment did
    not bind. *body_association_unknown* is true when the ticket body's
    resolutions section did not bind because its author's association is unknown.
    """

    comments_need_snapshot: bool = False
    comment_path: bool = True
    unbound_reason: str | None = None
    body_association_unknown: bool = False


_DEFAULT_NOTES: Final = CommentNotes()


def _how_to_answer(ticket_id: str, client_name: str, *, notes: CommentNotes) -> str:
    text = (
        "### How to answer\n\n"
        f"Run `cw dev-queue resolve {ticket_id} -c {client_name}` to answer each "
        "numbered item above on the dev-queue row (no tracker comment needed). "
    )
    if notes.comments_need_snapshot:
        text += (
            "On this tracker a ticket comment closes an item only when cw's ticket "
            "snapshot lists it as a binding operator comment or as the Pre-flight "
            "Resolutions comment, so with no snapshot on the row no comment closes "
            "anything. The newest Pre-flight Resolutions comment binds whoever wrote "
            "it, unless an agent did; a ticket-body Pre-flight Resolutions section "
            "binds in its place. The dev-queue row wins point by point over either."
        )
    else:
        text += (
            "The newest Pre-flight Resolutions comment by an owner, member or "
            "collaborator of the repository is also read, unless an agent wrote it; "
            "a ticket-body Pre-flight Resolutions section binds in its place when "
            "the issue's author is one of them. The dev-queue row wins point by "
            "point over either."
        )
    if notes.body_association_unknown:
        text += (
            "\n\nThe ticket body's Pre-flight Resolutions section did not bind: "
            f"{ASSOCIATION_UNKNOWN_HINT}."
        )
    return text


def _comment_approval(ticket_id: str, client_name: str, notes: CommentNotes) -> str:
    """What a comment can do for the approval, and why a token comment did not."""
    approve = f"`cw dev-queue approve {ticket_id} -c {client_name}`"
    if not notes.comment_path:
        return (
            "`bindings.tickets.operator_ids` is empty, so no comment can approve; "
            f"run {approve}."
        )
    text = (
        "A comment approval counts only when its author is in "
        "`bindings.tickets.operator_ids`, it carries the token line "
        f"`{APPROVAL_LINE}` as its own line directly after this park, and the draft "
        "is unchanged since this park; a changed plan consumes it and the plan parks "
        "again."
    )
    if notes.unbound_reason is None:
        return text
    return (
        f"{text}\n\nA comment carrying the approval token did not bind: "
        f"`{notes.unbound_reason}`. Check `bindings.tickets.operator_ids`, or run "
        f"{approve}."
    )


def _approval_requested(
    ticket_id: str,
    client_name: str,
    current: str | None,
    approved: str | None,
    *,
    mismatch: bool,
    notes: CommentNotes,
) -> str:
    revoked = (
        "The earlier approval was revoked by a **fingerprint mismatch**: the "
        "draft changed after it was approved.\n\n"
        if mismatch
        else ""
    )
    return (
        "### Approval requested\n\n"
        f"{revoked}This plan is classified Large. Run "
        f"`cw dev-queue approve {ticket_id} -c {client_name}`: it stamps "
        "`plan_approved_at` and `plan_approved_fingerprint` on the dev-queue "
        "row. The row approval is bound to this draft: if the draft changes "
        "before the next dispatch it no longer matches and the plan parks "
        "again, unless no operator-authority comment is newer than the approval "
        "and the ticket body is unchanged, in which case the approval still "
        "stands (the operator-authority alternate). "
        f"{_comment_approval(ticket_id, client_name, notes)}\n\n"
        f"- current draft fingerprint: `{current or 'none'}`\n"
        f"- approved fingerprint: `{approved or 'none'}`"
    )


def render_park_comment(
    *,
    ticket_id: str,
    client_name: str,
    result: AutoDevResult,
    draft_body: str,
    approved_fingerprint: str | None,
    advisory_findings: Sequence[str],
    mismatch: bool = False,
    note: str | None = None,
    open_findings: Sequence[str] = (),
    decision_ordinal: int | None = None,
    advisory_failures: Sequence[str] = (),
    comments: CommentNotes = _DEFAULT_NOTES,
) -> str:
    """The consolidated park comment for a park exit.

    Sections, in order: the numbered open items, the decision park line
    (when *decision_ordinal* is given, #4256), *note* (a capped or
    stub-blocked round's ``### Round blocked`` explanation, #3464), ``### How
    to answer`` (when an item is open), the advisory station findings (when
    any), the findings still open on the plan findings ledger (when any,
    #4254), what failed during the advisory run without blocking it (when
    anything did, #4397), ``### Approval requested`` (Large tier, never on a
    decision park) and the draft. It never prints the pre-flight resolutions
    marker literal. *comments* says what a ticket comment can do here.
    """
    sections = [PARK_HEADER, _scan_items(result)]
    if decision_ordinal is not None:
        sections.append(
            f"{decision_park_heading(decision_ordinal)}\n\n"
            "The numbered items above are open decisions from plan review."
        )
    if note is not None:
        sections.append(f"### Round blocked\n\n{note}")
    if result.ambiguities or result.premises:
        sections.append(
            _how_to_answer(
                ticket_id,
                client_name,
                notes=comments,
            )
        )
    if advisory_findings:
        sections.append(
            "### Advisory plan-review findings (address in the same round)\n\n"
            + "\n".join(advisory_findings)
        )
    if open_findings:
        sections.append(
            "### Findings still open on the ledger\n\n" + "\n".join(open_findings)
        )
    if advisory_failures:
        sections.append("### Advisory run failures\n\n" + "\n".join(advisory_failures))
    if decision_ordinal is None and result.scope.tier == SCOPE_TIER_LARGE:
        sections.append(
            _approval_requested(
                ticket_id,
                client_name,
                result.plan_draft_fingerprint,
                approved_fingerprint,
                mismatch=mismatch,
                notes=comments,
            )
        )
    sections.append(
        "### Draft plan (unreviewed — context only)\n\n" + draft_body.rstrip()
    )
    return "\n\n".join(sections) + "\n"


#: The marker prefix of a park comment; a plan of record uses ``plan``.
PARK_MARKER_PREFIX: Final = "park"
#: The marker prefix of a completing plan's comment.
PLAN_MARKER_PREFIX: Final = "plan"
#: The marker prefix of the ``## Blocking Review Findings`` comment (#3464);
#: plan-of-record recovery keys on ``plan-``, so it is never read as a plan.
BLOCKING_MARKER_PREFIX: Final = "blocking"

#: Which of the three codex PLAN comments an exit posts.
PlanCommentKind = Literal["plan", "park", "blocking"]
_MARKER_PREFIXES: Final[dict[str, str]] = {
    "plan": PLAN_MARKER_PREFIX,
    "park": PARK_MARKER_PREFIX,
    "blocking": BLOCKING_MARKER_PREFIX,
}
#: The producer slug both the plan and park comments enqueue under (T2 reads it).
PLAN_PRODUCER: Final = "codex-plan"


def post_plan_comment(
    *,
    task: TicketTask,
    client: ClientConfig,
    worktree: Path,
    sid: str,
    text: str,
    artifact_path: Path | None,
    kind: PlanCommentKind,
) -> None:
    """Enqueue *text* as the plan, park or blocking comment; never raises.

    *artifact_path* is the durable copy the events name (``None`` when the
    file is absent). *kind* selects the marker prefix (``plan-``, ``park-`` or
    ``blocking-``), so a park or blocking comment and a plan of record never
    share a marker. A thin wrapper over
    :func:`cw.codex_stage_post.post_stage_comment` with ``kind="plan"``.
    """
    post_stage_comment(
        task=task,
        client=client,
        worktree=worktree,
        sid=sid,
        text=text,
        artifact_path=artifact_path,
        kind=PLAN_COMMENT_KIND,
        producer=PLAN_PRODUCER,
        marker_prefix=_MARKER_PREFIXES[kind],
    )
