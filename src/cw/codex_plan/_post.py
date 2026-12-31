"""Render the codex PLAN stage's ticket comments; nothing here posts (#4601).

``cw plan-comment`` prints one of these and the session that runs it posts it:

- :func:`compose_plan_post` is a turn's own comment, from the draft and the
  questions file it wrote: the consolidated park when something is open for an
  answer or an approval, else the plain draft.
- :func:`render_park_comment` is that park, and also the ledger's decision park,
  whose items carry ids an answer must name.

A turn's comment never carries the sign-off markers: the review stations run
after it is posted.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from cw.auto_dev_result import SCOPE_TIER_LARGE
from cw.codex_plan._result import draft_body
from cw.plan_files import parse_plan_scope_tier
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.plan_review import (
    decision_item_id,
    decision_park_heading,
    resolve_command_text,
)
from cw.stage_verification.plan_gates import has_approval_evidence

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from cw.models import TicketTask
    from cw.plan_questions import PlanQuestions

__all__ = [
    "ASSOCIATION_UNKNOWN_HINT",
    "PARK_HEADER",
    "PLAN_MARKER_PREFIX",
    "PLAN_POST_HEADER",
    "PLAN_PRODUCER",
    "CommentNotes",
    "compose_plan_post",
    "fingerprint_line",
    "render_decision_items",
    "render_park_comment",
]

PARK_HEADER: Final = "## Pending Verification Scan"
#: The first line of a draft posted with nothing for the operator to answer.
PLAN_POST_HEADER: Final = "## Draft plan (unreviewed)"

#: Why a resolutions comment or body with no recorded author association failed.
ASSOCIATION_UNKNOWN_HINT: Final = (
    "no author association recorded: the lookup may have failed, or check that "
    "tracking.primary.system is github-issues"
)


def _item_lines(number: int, item: Mapping[str, Any], lead_keys: Sequence[str]) -> str:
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


def _scan_items(
    ambiguities: Sequence[Mapping[str, Any]], premises: Sequence[Mapping[str, Any]]
) -> str:
    items = [_item_lines(i, a, ("question",)) for i, a in enumerate(ambiguities, 1)]
    offset = len(items)
    items.extend(
        _item_lines(offset + i, p, ("claim", "premise"))
        for i, p in enumerate(premises, 1)
    )
    return "\n".join(items) if items else "No open ambiguities or premises."


def render_decision_items(items: Sequence[Mapping[str, Any]], ordinal: int) -> str:
    """A decision park's numbered items and its ordinal line, as its comment has them.

    The text an answer is checked against while the park is not on the ticket.
    """
    return f"{_scan_items(items, [])}\n\n{decision_park_heading(ordinal)}"


@dataclass(frozen=True)
class CommentNotes:
    """What the park text says about the ticket's own resolutions.

    *body_association_unknown* is true when the ticket body's
    resolutions section did not bind because its author's association is unknown.
    """

    body_association_unknown: bool = False


_DEFAULT_NOTES: Final = CommentNotes()


def fingerprint_line(fingerprint: str) -> str:
    """The line that names the draft a comment shows."""
    return f"Draft fingerprint: `{fingerprint}`"


def _how_to_answer(ticket_id: str, client_name: str, *, notes: CommentNotes) -> str:
    text = (
        "### How to answer\n\n"
        "Write your answers to a decisions file, numbered as the items above, then "
        f"run `{resolve_command_text(ticket_id, client_name)}`. It records them on "
        "the dev-queue row (no tracker comment needed)."
    )
    if notes.body_association_unknown:
        text += (
            "\n\nThe ticket body's Pre-flight Resolutions section did not bind: "
            f"{ASSOCIATION_UNKNOWN_HINT}."
        )
    return text


def _how_to_answer_decisions(
    ticket_id: str, client_name: str, *, ordinal: int, count: int
) -> str:
    ids = ", ".join(f"`{decision_item_id(ordinal, n)}`" for n in range(1, count + 1))
    return (
        "### How to answer\n\n"
        f"The items above are, in order: {ids}. Write your answers to a decisions "
        "file, starting each answer line with its item id, then run "
        f"`{resolve_command_text(ticket_id, client_name)}`. An answer that does not "
        "name its id may not be applied."
    )


def _approval_requested(
    ticket_id: str,
    client_name: str,
    current: str | None,
    approved: str | None,
    *,
    mismatch: bool,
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
        "again. No ticket comment approves a plan.\n\n"
        f"- current draft fingerprint: `{current or 'none'}`\n"
        f"- approved fingerprint: `{approved or 'none'}`"
    )


def render_park_comment(
    *,
    ticket_id: str,
    client_name: str,
    ambiguities: Sequence[Mapping[str, Any]],
    premises: Sequence[Mapping[str, Any]],
    tier: str | None,
    fingerprint: str,
    approved_fingerprint: str | None,
    draft_body: str,
    mismatch: bool = False,
    decision_ordinal: int | None = None,
    comments: CommentNotes = _DEFAULT_NOTES,
) -> str:
    """The consolidated park comment.

    Sections, in order: the header, the draft's fingerprint, the numbered open
    items, the decision park line (when *decision_ordinal* is given, #4256),
    ``### How to answer`` (when an item is open), ``### Approval requested``
    (Large tier, never on a decision park) and the draft. The header stays first:
    a park comment is recognised by it. The fingerprint comes before the items, so
    no item's text runs on into it. It never prints the pre-flight resolutions
    marker literal. *comments* adds why the body's resolutions did not bind.
    """
    sections = [
        PARK_HEADER,
        fingerprint_line(fingerprint),
        _scan_items(ambiguities, premises),
    ]
    count = len(ambiguities) + len(premises)
    if decision_ordinal is not None:
        sections.append(
            f"{decision_park_heading(decision_ordinal)}\n\n"
            "The numbered items above are open decisions from plan review."
        )
        sections.append(
            _how_to_answer_decisions(
                ticket_id, client_name, ordinal=decision_ordinal, count=count
            )
        )
    elif count:
        sections.append(_how_to_answer(ticket_id, client_name, notes=comments))
    if decision_ordinal is None and tier == SCOPE_TIER_LARGE:
        sections.append(
            _approval_requested(
                ticket_id,
                client_name,
                fingerprint,
                approved_fingerprint,
                mismatch=mismatch,
            )
        )
    sections.append(
        "### Draft plan (unreviewed — context only)\n\n" + draft_body.rstrip()
    )
    return "\n\n".join(sections) + "\n"


def compose_plan_post(
    *,
    ticket_id: str,
    client_name: str,
    draft_text: str,
    questions: PlanQuestions,
    row: TicketTask | None,
    plan_only: bool,
    comments: CommentNotes,
) -> str:
    """The comment a PLAN turn posts for *draft_text*, as the turn wrote it.

    The park text when a question is open, or when a Large draft has no row
    approval of exactly this text; *plan_only* (a revision, whose questions are
    already on the ticket) and everything else get the plain draft. The
    fingerprint is the one cw computes from the same file after the turn.
    """
    body = draft_body(draft_text)
    fingerprint = compute_plan_draft_fingerprint(body)
    tier = parse_plan_scope_tier(body)
    evidence = row is not None and has_approval_evidence(row)
    approved = row.plan_approved_fingerprint if row is not None else None
    needs_approval = tier == SCOPE_TIER_LARGE and not (
        evidence and approved == fingerprint
    )
    items = questions.ambiguities or questions.premises
    if not plan_only and (items or needs_approval):
        return render_park_comment(
            ticket_id=ticket_id,
            client_name=client_name,
            ambiguities=questions.ambiguities,
            premises=questions.premises,
            # An approved Large draft with open questions asks for no approval.
            tier=tier if needs_approval else None,
            fingerprint=fingerprint,
            approved_fingerprint=approved,
            draft_body=body,
            mismatch=evidence and approved != fingerprint,
            comments=comments,
        )
    sections = [PLAN_POST_HEADER, fingerprint_line(fingerprint)]
    if needs_approval:
        sections.append(
            _approval_requested(
                ticket_id,
                client_name,
                fingerprint,
                approved,
                mismatch=evidence,
            )
        )
    sections.append(body.rstrip())
    return "\n\n".join(sections) + "\n"


#: The marker prefix and producer slug of the plan comments cw itself enqueued
#: before #4601. Nothing writes them now; outbox recovery still reads old entries.
PLAN_MARKER_PREFIX: Final = "plan"
PLAN_PRODUCER: Final = "codex-plan"
