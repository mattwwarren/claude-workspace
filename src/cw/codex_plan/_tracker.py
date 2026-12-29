"""The codex PLAN resume round's read of the tracker state (#3464).

cw, not the model, computes what the resumed round compares: the tracker
fingerprint (``operator_comment=<id|none>|body_sha=<sha>``) and the
resolutions source identity (``row:<N>:<sha>``, ``comment:<id>``,
``body:<sha>`` or ``none``). Both are read from one ticket snapshot through
the trust evaluator (:func:`~cw.ticket_snapshot.bound_comments` with
``Purpose.OPERATOR_TEXT``), so the two rule sets (GitHub and every other
tracker) are the evaluator's, not ours. On top of it cw drops the comments
that are pipeline-authored without the agent marker: a pipeline fixed header
or a plan of record. ``minimized`` is never consulted.

Grants use :func:`is_pipeline_written`, the definition ``cw ticket snapshot``
reports with (either plan sign-off marker). Objections and staleness keep the
narrower :func:`is_pipeline_authored`, so no objection is lost.

Snapshot order is oldest first, as the tracker returned it; "newest" is the
LAST qualifying comment in that order, never a timestamp max.

Two views of the same comments (#4598). ``comments`` ignores what sessions
reported posting, so the fingerprint, the newer-comment delta and staleness never
lose an objection. ``granting_comments`` leaves claimed comments out, and is empty
while an unresolved claim holds the ticket's comment grants; resolutions and
settlements read that one.

The functions take the snapshot and the :class:`SnapshotContext` as
arguments and only classify; the resume gate decides what to do.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from cw.codex_fix_loop.constraints import RESOLUTIONS_MARKER
from cw.codex_plan._post import PARK_HEADER
from cw.codex_plan._settle import unlabelled
from cw.context_queue_metadata import operator_resolutions_source
from cw.dev_queue.lifecycle import _PLAN_SOUNDNESS_MARKER, _PLAN_SPEC_MARKER
from cw.gh import _PLAN_MARKER, PIPELINE_FIXED_HEADERS
from cw.plan_fingerprint import compute_body_sha, format_last_evaluated
from cw.ticket_snapshot import BindReason, Purpose, binding_reason, bound_comments

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence

    from cw.models.operator_resolution import OperatorResolution
    from cw.ticket_snapshot import SnapshotContext, TicketSnapshot

#: The ``none`` value of a source identity and of ``operator_comment``.
SOURCE_NONE: Final = "none"
COMMENT_SOURCE_PREFIX: Final = "comment:"
BODY_SOURCE_PREFIX: Final = "body:"
ROW_SOURCE_PREFIX: Final = "row:"

#: Friction while an unresolved claim holds the ticket's comment grants (#4598).
CLAIM_HOLD_FRICTION: Final = (
    "posted-comment-id-unresolved: comment approvals, resolutions and settlements "
    "are held until the next successful lookup"
)

# A markdown ATX heading line (the body section starts at the last one).
_HEADING = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$)")


@dataclass(frozen=True)
class AuthorityComment:
    """One entry of the ordered authority stream (#3465).

    Unfiltered by the fingerprint's operator rules, so the staleness guard can
    see a later park header or operator comment that the filtered ``comments``
    tuple cannot express. ``operator`` is an operator-authority comment,
    ``approver`` one that may carry a plan-approval token (operator identity),
    ``header`` a pipeline fixed-header comment and ``park`` a park header.
    """

    id: str
    body: str
    operator: bool
    approver: bool
    header: bool
    park: bool


@dataclass(frozen=True)
class TrackerObservation:
    """What one ticket snapshot shows the resumed round.

    ``observed`` is False when there is no snapshot or the context cannot
    read comments: the comment and body channels are then unobserved and
    every other field is empty. ``comments`` are the operator-authority
    comments (``{id, body, ...}`` dicts), oldest first.
    """

    observed: bool
    comments: tuple[dict[str, object], ...] = ()
    body: str = ""
    #: The ordered authority stream, oldest first (empty when unobserved).
    authority_stream: tuple[AuthorityComment, ...] = ()
    #: ``comments`` that may grant: none claimed by a session, none while held.
    granting_comments: tuple[dict[str, object], ...] = ()
    #: An unresolved claim holds every comment grant (GitHub rules only).
    held: bool = False
    #: ``(body, reason)`` of each comment a person may have written that cannot
    #: approve, oldest first; the reason is the evaluator's.
    unapproving: tuple[tuple[str, str], ...] = ()

    @property
    def operator_comment(self) -> str:
        """The newest operator-authority comment id, or ``none``."""
        return str(self.comments[-1]["id"]) if self.comments else SOURCE_NONE

    @property
    def body_sha(self) -> str:
        return compute_body_sha(self.body)

    @property
    def fingerprint(self) -> str | None:
        """The ``plan-stage-last-evaluated`` value, ``None`` when unobserved."""
        if not self.observed:
            return None
        return format_last_evaluated(self.operator_comment, self.body_sha)

    def marker_comment_ids(self) -> list[str]:
        """The ids of the comments carrying the resolutions marker, oldest first."""
        return _marker_ids(self.comments)

    def granting_marker_comment_ids(self) -> list[str]:
        """:meth:`marker_comment_ids` of the comments that may grant."""
        return _marker_ids(self.granting_comments)


@dataclass(frozen=True)
class ResolutionsSource:
    """The round's current resolutions source and the friction its choice adds.

    ``current`` is ``None`` when it cannot be determined: no row resolution
    and the comment and body channels are unobserved.
    """

    current: str | None
    friction: tuple[str, ...] = ()


def _body(comment: dict[str, object]) -> str:
    body = comment.get("body")
    return body if isinstance(body, str) else ""


def _marker_ids(comments: Sequence[dict[str, object]]) -> list[str]:
    return [str(c["id"]) for c in comments if RESOLUTIONS_MARKER in _body(c)]


def is_pipeline_authored(body: str) -> bool:
    """A fixed-header pipeline comment or a plan of record (not agent-marked)."""
    return body.lstrip().startswith(PIPELINE_FIXED_HEADERS) or _PLAN_MARKER in body


def has_pipeline_header(body: str) -> bool:
    """A pipeline fixed header, with an optional ``(part i of N)`` label stripped."""
    text, _, _ = unlabelled(body)
    return text.startswith(PIPELINE_FIXED_HEADERS)


def is_plan_of_record(body: str) -> bool:
    """Either sign-off marker; the ``approved_plan`` purpose reads only the first."""
    return _PLAN_SPEC_MARKER in body or _PLAN_SOUNDNESS_MARKER in body


def is_pipeline_written(body: str) -> bool:
    """A comment that grants nothing: a fixed header or a plan of record."""
    return has_pipeline_header(body) or is_plan_of_record(body)


def _without(
    comments: Sequence[dict[str, object]], excluded: Callable[[str], bool]
) -> tuple[dict[str, object], ...]:
    return tuple(c for c in comments if not excluded(_body(c)))


def _operator_text(
    snapshot: TicketSnapshot, ctx: SnapshotContext
) -> list[dict[str, object]]:
    """The bound operator text, claimed comments included.

    Why claims are not passed: this feeds staleness and the newer-comment delta,
    where dropping a comment would drop an objection.
    """
    return bound_comments(
        snapshot,
        ctx,
        Purpose.OPERATOR_TEXT,
        claimed_ids=frozenset(),
        claim_hold=False,
    )


def _authority_stream(
    snapshot: TicketSnapshot,
    ctx: SnapshotContext,
    *,
    claimed_ids: Collection[str],
    claim_hold: bool,
) -> tuple[AuthorityComment, ...]:
    """The ordered stream: operator comments and pipeline-header comments.

    A claimed or held comment stays ``operator`` but is no ``approver``, so it
    cannot approve and still makes an earlier approval stale.
    """
    operator_ids = {str(c["id"]) for c in _operator_text(snapshot, ctx)}
    approver_ids = {
        str(c["id"])
        for c in bound_comments(
            snapshot,
            ctx,
            Purpose.APPROVAL_COMMENT,
            claimed_ids=claimed_ids,
            claim_hold=claim_hold,
        )
    }
    stream: list[AuthorityComment] = []
    for comment in snapshot.comments:
        header = has_pipeline_header(comment.body)
        operator = (
            not header
            and comment.id in operator_ids
            and not is_pipeline_authored(comment.body)
        )
        if not (header or operator):
            continue
        text, index, _ = unlabelled(comment.body)
        stream.append(
            AuthorityComment(
                id=comment.id,
                body=comment.body,
                operator=operator,
                approver=operator
                and comment.id in approver_ids
                and not is_pipeline_written(comment.body),
                header=header,
                park=index == 1 and text.startswith(PARK_HEADER),
            )
        )
    return tuple(stream)


def _unapproving(
    snapshot: TicketSnapshot,
    ctx: SnapshotContext,
    *,
    claimed_ids: Collection[str],
    claim_hold: bool,
) -> tuple[tuple[str, str], ...]:
    """Why each comment cannot approve, pipeline and agent comments left out."""
    pairs: list[tuple[str, str]] = []
    for comment in snapshot.comments:
        if comment.agent_authored or has_pipeline_header(comment.body):
            continue
        reason = binding_reason(
            comment,
            ctx,
            Purpose.APPROVAL_COMMENT,
            claimed_ids=claimed_ids,
            claim_hold=claim_hold,
        )
        if reason is not BindReason.BOUND:
            pairs.append((comment.body, reason.value))
    return tuple(pairs)


def observe_tracker(
    snapshot: TicketSnapshot | None,
    ctx: SnapshotContext,
    *,
    claimed_ids: Collection[str],
    claim_hold: bool,
) -> TrackerObservation:
    """Classify *snapshot* under *ctx*; unobserved when absent or unreadable.

    *claimed_ids* and *claim_hold* are the row's ``cw.posted_comments`` values.
    """
    if snapshot is None or not ctx.comments_readable:
        return TrackerObservation(observed=False)
    granting = bound_comments(
        snapshot,
        ctx,
        Purpose.OPERATOR_GRANT,
        claimed_ids=claimed_ids,
        claim_hold=claim_hold,
    )
    return TrackerObservation(
        observed=True,
        comments=_without(_operator_text(snapshot, ctx), is_pipeline_authored),
        body=snapshot.body,
        authority_stream=_authority_stream(
            snapshot, ctx, claimed_ids=claimed_ids, claim_hold=claim_hold
        ),
        granting_comments=_without(granting, is_pipeline_written),
        held=ctx.applies_claim_hold and claim_hold,
        unapproving=_unapproving(
            snapshot, ctx, claimed_ids=claimed_ids, claim_hold=claim_hold
        ),
    )


def body_resolutions_section(body: str) -> str | None:
    """The body's resolutions section, stripped; ``None`` without the marker.

    The section runs from the last markdown heading before the (first)
    marker line through the marker line; with no heading before it, from
    the start of the body.
    """
    lines = body.splitlines()
    marker_index = next(
        (i for i, line in enumerate(lines) if RESOLUTIONS_MARKER in line), None
    )
    if marker_index is None:
        return None
    start = 0
    for i in range(marker_index, -1, -1):
        if _HEADING.match(lines[i]):
            start = i
            break
    return "\n".join(lines[start : marker_index + 1]).strip()


def body_source(body: str) -> str | None:
    """``body:<sha>`` of the body's resolutions section, ``None`` without one."""
    section = body_resolutions_section(body)
    if section is None:
        return None
    digest = hashlib.sha256(section.encode("utf-8")).hexdigest()
    return f"{BODY_SOURCE_PREFIX}{digest}"


def _mirror_friction(ids: Sequence[str], highest_round: int) -> tuple[str, ...]:
    return tuple(
        f"resolutions-comment-ignored-as-mirror: comment {comment_id} carries the "
        "preflight marker but the dev-queue row already holds operator_resolutions "
        f"(round {highest_round}); record it with cw dev-queue resolve"
        for comment_id in ids
    )


def discover_resolutions_source(
    resolutions: Sequence[OperatorResolution], observation: TrackerObservation
) -> ResolutionsSource:
    """The round's current resolutions source identity.

    Row first: a non-empty row list is the sole source, and each observed
    (human-posted) marker comment is an un-tallied mirror. Otherwise a
    marker-bearing body section outranks comments (body-over-comment, so a
    comment echoing the body never trips the multi-marker rule); otherwise
    the newest marker comment wins, with a ``multi-marker`` friction line when
    there is more than one. ``none`` when nothing carries the marker.

    Only a comment that may grant is a source: a claimed one is skipped, and
    while an unresolved claim holds the ticket none is (#4598).
    """
    row = operator_resolutions_source(resolutions)
    if row is not None:
        highest = max(resolution.round for resolution in resolutions)
        mirrors = observation.marker_comment_ids() if observation.observed else []
        return ResolutionsSource(row, _mirror_friction(mirrors, highest))
    if not observation.observed:
        return ResolutionsSource(None)
    body = body_source(observation.body)
    if body is not None:
        return ResolutionsSource(body)
    if observation.held:
        return ResolutionsSource(SOURCE_NONE, (CLAIM_HOLD_FRICTION,))
    markers = observation.granting_marker_comment_ids()
    if not markers:
        return ResolutionsSource(SOURCE_NONE)
    friction: tuple[str, ...] = ()
    if len(markers) > 1:
        friction = (
            f"multi-marker: {len(markers)} resolution comments found — newest "
            "(last in snapshot order) used; consolidate via /harden-ticket when "
            "convenient",
        )
    return ResolutionsSource(f"{COMMENT_SOURCE_PREFIX}{markers[-1]}", friction)


def source_observed(source: str, observation: TrackerObservation) -> bool:
    """Whether a ``comment:`` or ``body:`` *source* is positively observed.

    A comment source is observed when that comment is still a bound marker
    comment; a body source when the body's resolutions section is still
    present (whatever its digest). Absence is never evidence of a change; an
    unobserved round has no marker comments and an empty body.
    """
    if source.startswith(COMMENT_SOURCE_PREFIX):
        comment_id = source.removeprefix(COMMENT_SOURCE_PREFIX)
        return comment_id in observation.marker_comment_ids()
    if source.startswith(BODY_SOURCE_PREFIX):
        return body_source(observation.body) is not None
    return False


__all__ = [
    "BODY_SOURCE_PREFIX",
    "CLAIM_HOLD_FRICTION",
    "COMMENT_SOURCE_PREFIX",
    "ROW_SOURCE_PREFIX",
    "SOURCE_NONE",
    "AuthorityComment",
    "ResolutionsSource",
    "TrackerObservation",
    "body_resolutions_section",
    "body_source",
    "discover_resolutions_source",
    "has_pipeline_header",
    "is_pipeline_authored",
    "is_pipeline_written",
    "is_plan_of_record",
    "observe_tracker",
    "source_observed",
]
