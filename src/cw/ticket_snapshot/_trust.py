"""What each comment of a ticket snapshot may do, as ``cw ticket snapshot`` reports it.

RFC 0028 H1 (#4599). A stage cannot judge from prose who may approve, answer or
waive, so the helper reports it per comment and the stage reads the answer. The
answer is the trust evaluator's (:mod:`cw.ticket_snapshot._binding`): this module
adds no rule about who binds, and says why a comment does not.

Two fields are derived for the stages:

- ``grants``: the grant purposes that bind. ``operator_grant`` and
  ``approval_token`` are left out for a comment the pipeline wrote (a fixed
  header, a plan of record, the plan-approval audit comment).
- ``holds``: the comment is an objection, a constraint and newer operator
  authority. Off GitHub an unmarked comment whose author could not be matched to
  ``operator_ids`` still holds, so a failed identity check never drops an
  objection. It never grants because of it.

``body_resolutions_bind`` and ``body_resolutions_reason`` say the same for a
resolutions section in the ticket body, from the author alone: whether the body has
one is the stage's to read (#4653).

Not detected: a comment the session left out, altered text, or a misreported
author id.

Not re-exported from :mod:`cw.ticket_snapshot`: only ``cw ticket snapshot`` uses it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from cw.gh.issues import (
    PLAN_APPROVED_AUDIT_PREFIX,
    has_pipeline_header,
    is_plan_of_record,
)
from cw.ticket_snapshot._binding import (
    BindReason,
    Purpose,
    binding_reason,
    body_reason,
    bound_comments,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from cw.ticket_snapshot._binding import SnapshotContext
    from cw.ticket_snapshot._models import SnapshotComment, TicketSnapshot

#: The purposes that let a comment change what a stage may do.
GRANT_PURPOSES: Final = (
    Purpose.OPERATOR_GRANT,
    Purpose.VOIDED_AND_SETTLE,
    Purpose.APPROVAL_COMMENT,
    Purpose.APPROVED_PLAN,
    Purpose.PREFLIGHT_RESOLUTIONS,
)
#: Grants a comment the pipeline wrote never gives, whoever its author is.
_OPERATOR_ONLY: Final = frozenset({Purpose.OPERATOR_GRANT, Purpose.APPROVAL_COMMENT})
_IDENTITY_REASONS: Final = frozenset(
    {
        BindReason.NO_OPERATOR_IDS,
        BindReason.AUTHOR_ID_MISSING,
        BindReason.AUTHOR_NOT_OPERATOR,
        BindReason.AUTHOR_CONFLICT,
    }
)


def _binding(
    snapshot: TicketSnapshot,
    comment: SnapshotComment,
    ctx: SnapshotContext,
    purpose: Purpose,
    *,
    claimed_ids: Collection[str],
    claim_hold: bool,
    gh_login: str | None,
) -> dict[str, object]:
    """One comment's result for *purpose*.

    ``binds`` asks :func:`bound_comments` about this comment alone, so two
    comments sharing an id never borrow each other's answer.
    """
    single = snapshot.model_copy(update={"comments": [comment]})
    bound = bound_comments(
        single,
        ctx,
        purpose,
        claimed_ids=claimed_ids,
        claim_hold=claim_hold,
        gh_login=gh_login,
    )
    reason = binding_reason(
        comment,
        ctx,
        purpose,
        claimed_ids=claimed_ids,
        claim_hold=claim_hold,
        gh_login=gh_login,
    )
    return {"binds": bool(bound), "reason": reason.value}


def _holds(
    comment: SnapshotComment,
    operator_text: Mapping[str, object],
    *,
    pipeline_written: bool,
) -> bool:
    if pipeline_written:
        return False
    if operator_text["binds"]:
        return True
    # GitHub checks no author for operator text, so it never gives these reasons.
    return not comment.agent_authored and operator_text["reason"] in _IDENTITY_REASONS


def build_trust_report(
    snapshot: TicketSnapshot,
    ctx: SnapshotContext,
    *,
    claimed_ids: Collection[str],
    claim_hold: bool,
    readable: bool,
    gh_login: str | None,
) -> dict[str, object]:
    """The ``trust`` object: one entry per comment, in snapshot order.

    *readable* is False when the row's claims or its previous snapshot could not
    be read: every grant is then ``undetermined`` and withheld, while what holds
    is still reported. No comment body or author name is included.
    """
    entries: list[dict[str, object]] = []
    for comment in snapshot.comments:
        bindings = {
            purpose: _binding(
                snapshot,
                comment,
                ctx,
                purpose,
                claimed_ids=claimed_ids,
                claim_hold=claim_hold,
                gh_login=gh_login,
            )
            if readable or purpose not in GRANT_PURPOSES
            else {"binds": False, "reason": BindReason.UNDETERMINED.value}
            for purpose in Purpose
        }
        header = has_pipeline_header(comment.body)
        plan = is_plan_of_record(comment.body)
        audit = PLAN_APPROVED_AUDIT_PREFIX in comment.body
        withheld = _OPERATOR_ONLY if header or plan or audit else frozenset()
        entries.append(
            {
                "id": comment.id,
                "agent_authored": comment.agent_authored,
                "author_conflict": comment.author_conflict,
                "pipeline_header": header,
                "plan_of_record": plan,
                "holds": _holds(
                    comment,
                    bindings[Purpose.OPERATOR_TEXT],
                    pipeline_written=header or plan,
                ),
                "grants": [
                    purpose.value
                    for purpose in GRANT_PURPOSES
                    if bindings[purpose]["binds"] and purpose not in withheld
                ],
                "bindings": {p.value: result for p, result in bindings.items()},
            }
        )
    body = body_reason(snapshot, ctx)
    return {
        "operator_ids_configured": bool(ctx.operator_ids),
        "body_resolutions_bind": body is BindReason.BOUND,
        "body_resolutions_reason": body.value,
        "purposes": [purpose.value for purpose in Purpose],
        "comments": entries,
    }
