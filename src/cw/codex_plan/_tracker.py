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
while an unresolved claim holds the ticket's comment grants; settlements read
that one.

The pre-flight resolutions are read apart from both (RFC 0028 C1a, #4653), by the
evaluator's one author rule (``Purpose.PREFLIGHT_RESOLUTIONS``): neither the
operator ids nor ``observed`` limits them, so they are read whenever a snapshot
exists. ``resolutions_comments`` may direct this run; ``marker_comments`` ignores
claims and only says whether an applied source is still there. The dev-queue row
does not replace them: both reach the turn, and the row wins point by point
(:func:`join_resolutions`).

The functions take the snapshot and the :class:`SnapshotContext` as
arguments and only classify; the resume gate decides what to do.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final

from cw.codex_plan._post import ASSOCIATION_UNKNOWN_HINT, PARK_HEADER
from cw.context_queue_metadata import operator_resolutions_source
from cw.gh import _PLAN_MARKER, AGENT_COMMENT_MARKER, PIPELINE_FIXED_HEADERS
from cw.gh.issues import (
    RESOLUTIONS_MARKER,
    has_pipeline_header,
    is_plan_of_record,
    unlabelled,
)
from cw.plan_fingerprint import compute_body_sha, format_last_evaluated
from cw.ticket_snapshot import (
    BindReason,
    Purpose,
    binding_reason,
    body_binds,
    body_reason,
    bound_comments,
    unbound_resolutions,
)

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
#: Friction for a marker-bearing comment, or the ``body``, that does not bind.
UNBOUND_FRICTION_PREFIX: Final = "preflight-resolutions-unbound: "
_UNREAD_FRICTION: Final = (
    "preflight-resolutions-unread: no ticket snapshot; no ticket comment or body "
    "section binds this turn"
)
_UNREAD_FRICTION_NON_GITHUB: Final = (
    "preflight-resolutions-unread: no ticket snapshot; no ticket comment binds this "
    "turn; the ticket body's marker section still binds"
)
_UNREAD_TEXT: Final = (
    "cw could not read a ticket snapshot: no ticket comment or body section binds "
    "this turn."
)
_UNREAD_TEXT_NON_GITHUB: Final = (
    "cw could not read a ticket snapshot: no ticket comment binds this turn. The "
    "ticket body's pre-flight resolutions marker section, which you read yourself, "
    "still binds; row entries win where they conflict with it."
)
#: Between the hardening text and the row entries when both apply.
_ROW_WINS_LINE: Final = (
    "Row entries win point by point where they conflict with the above:"
)
_NO_RESOLUTIONS: Final = "None: no pre-flight resolution binds this turn."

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
    read operator comments: the fingerprint and every operator-comment field are
    then empty. ``snapshot_read`` says a snapshot exists at all; the body and the
    pre-flight resolutions fields are filled from it whatever ``observed`` says.
    ``comments`` are the operator-authority comments (``{id, body, ...}`` dicts),
    oldest first.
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
    snapshot_read: bool = False
    #: The client's declared tracker is not GitHub (set with no snapshot too).
    declared_non_github: bool = False
    #: The issue author's own resolutions section would bind.
    body_binds: bool = False
    #: The body has a section, and only an unknown association keeps it unbound.
    body_association_unknown: bool = False
    #: The resolutions comments that may direct this run, oldest first.
    resolutions_comments: tuple[dict[str, object], ...] = ()
    #: The same, claimed and held ones included.
    marker_comments: tuple[dict[str, object], ...] = ()
    #: ``(comment id or "body", reason)`` of each marker that does not bind; an
    #: agent-marked comment and a held one are left out.
    unbound: tuple[tuple[str, str], ...] = ()

    @property
    def binding_section(self) -> str | None:
        """The body's resolutions section when it binds, else ``None``."""
        if not self.body_binds:
            return None
        return body_resolutions_section(self.body)

    @property
    def delivered_comment(self) -> dict[str, object] | None:
        """The resolutions comment a turn gets; ``None``: the body, or nothing."""
        if self.binding_section is not None or not self.resolutions_comments:
            return None
        return self.resolutions_comments[-1]

    @property
    def settling_comment_ids(self) -> list[str]:
        """The comments a settlement may name: the grants, then the resolutions."""
        settling = (*self.granting_comments, *self.resolutions_comments)
        return list(dict.fromkeys(str(c["id"]) for c in settling))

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
        """The ids of the resolutions comments, claimed ones too, oldest first."""
        return [str(c["id"]) for c in self.marker_comments]

    def granting_marker_comment_ids(self) -> list[str]:
        """The ids of the resolutions comments that may direct this run."""
        return [str(c["id"]) for c in self.resolutions_comments]


@dataclass(frozen=True)
class ResolutionsSource:
    """The round's current resolutions source and the friction its choice adds.

    ``current`` is ``None`` when it cannot be determined: no row resolution
    and no ticket snapshot.
    """

    current: str | None
    friction: tuple[str, ...] = ()


def _body(comment: dict[str, object]) -> str:
    body = comment.get("body")
    return body if isinstance(body, str) else ""


def is_pipeline_authored(body: str) -> bool:
    """A fixed-header pipeline comment or a plan of record (not agent-marked)."""
    return body.lstrip().startswith(PIPELINE_FIXED_HEADERS) or _PLAN_MARKER in body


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


def _unbound(
    snapshot: TicketSnapshot,
    ctx: SnapshotContext,
    *,
    claimed_ids: Collection[str],
    claim_hold: bool,
) -> tuple[tuple[str, str], ...]:
    """Each resolutions marker that directs nothing, and why.

    A comment with the agent marker line is cw's own mirror and says nothing; a
    self-disclosing one without that line is named. A held comment has its own
    line (:data:`CLAIM_HOLD_FRICTION`).
    """
    pairs = [
        (comment.id, reason.value)
        for comment, reason in unbound_resolutions(
            snapshot,
            ctx,
            Purpose.PREFLIGHT_RESOLUTIONS,
            claimed_ids=claimed_ids,
            claim_hold=claim_hold,
        )
        if AGENT_COMMENT_MARKER not in comment.body
        and reason is not BindReason.CLAIM_HELD
    ]
    body = body_reason(snapshot, ctx)
    if RESOLUTIONS_MARKER in snapshot.body and body is not BindReason.BOUND:
        pairs.append(("body", body.value))
    return tuple(pairs)


def _observe_resolutions(
    snapshot: TicketSnapshot,
    ctx: SnapshotContext,
    *,
    claimed_ids: Collection[str],
    claim_hold: bool,
) -> TrackerObservation:
    """The fields that need a snapshot only, not a readable operator channel."""
    unbound = _unbound(snapshot, ctx, claimed_ids=claimed_ids, claim_hold=claim_hold)
    return TrackerObservation(
        observed=False,
        body=snapshot.body,
        held=ctx.applies_claim_hold and claim_hold,
        snapshot_read=True,
        declared_non_github=ctx.declared_non_github,
        body_binds=body_binds(snapshot, ctx),
        body_association_unknown=("body", BindReason.ASSOCIATION_UNKNOWN.value)
        in unbound,
        resolutions_comments=tuple(
            bound_comments(
                snapshot,
                ctx,
                Purpose.PREFLIGHT_RESOLUTIONS,
                claimed_ids=claimed_ids,
                claim_hold=claim_hold,
            )
        ),
        # Why no claims: an applied source that a session claimed is still there.
        marker_comments=tuple(
            bound_comments(
                snapshot,
                ctx,
                Purpose.PREFLIGHT_RESOLUTIONS,
                claimed_ids=frozenset(),
                claim_hold=False,
            )
        ),
        unbound=unbound,
    )


def observe_tracker(
    snapshot: TicketSnapshot | None,
    ctx: SnapshotContext,
    *,
    claimed_ids: Collection[str],
    claim_hold: bool,
) -> TrackerObservation:
    """Classify *snapshot* under *ctx*.

    With no snapshot everything is unobserved. With one whose operator comments
    the context cannot read, only the body and the pre-flight resolutions are.

    *claimed_ids* and *claim_hold* are the row's ``cw.posted_comments`` values.
    """
    if snapshot is None:
        return TrackerObservation(
            observed=False, declared_non_github=ctx.declared_non_github
        )
    resolutions = _observe_resolutions(
        snapshot, ctx, claimed_ids=claimed_ids, claim_hold=claim_hold
    )
    if not ctx.comments_readable:
        return resolutions
    granting = bound_comments(
        snapshot,
        ctx,
        Purpose.OPERATOR_GRANT,
        claimed_ids=claimed_ids,
        claim_hold=claim_hold,
    )
    return replace(
        resolutions,
        observed=True,
        comments=_without(_operator_text(snapshot, ctx), is_pipeline_authored),
        authority_stream=_authority_stream(
            snapshot, ctx, claimed_ids=claimed_ids, claim_hold=claim_hold
        ),
        granting_comments=_without(granting, is_pipeline_written),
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


def unbound_line(source: str, reason: str) -> str:
    """The friction line for a marker source (comment id or ``body``)."""
    line = f"{UNBOUND_FRICTION_PREFIX}{source} reason={reason}"
    if reason == BindReason.ASSOCIATION_UNKNOWN:
        return f"{line}; {ASSOCIATION_UNKNOWN_HINT}"
    return line


def discover_hardening_resolutions(
    observation: TrackerObservation,
) -> ResolutionsSource:
    """The ticket's own binding resolutions: the body section, or one comment.

    A body section that binds outranks the comments (body-over-comment, so a
    comment echoing the body never trips the multi-marker rule); otherwise the
    newest qualifying comment wins, with a ``multi-marker`` friction line when
    there is more than one. ``none`` when nothing binds, ``None`` with no
    snapshot. A claimed comment is skipped, and while an unresolved claim holds
    the ticket every comment is (#4598). Each marker that does not bind adds one
    friction line.
    """
    if not observation.snapshot_read:
        non_github = observation.declared_non_github
        unread = _UNREAD_FRICTION_NON_GITHUB if non_github else _UNREAD_FRICTION
        return ResolutionsSource(None, (unread,))
    unbound = tuple(unbound_line(*pair) for pair in observation.unbound)
    body = body_source(observation.body) if observation.body_binds else None
    held = (CLAIM_HOLD_FRICTION,) if observation.held else ()
    if body is not None:
        return ResolutionsSource(body, (*held, *unbound))
    if observation.held:
        return ResolutionsSource(SOURCE_NONE, (*held, *unbound))
    markers = observation.granting_marker_comment_ids()
    if not markers:
        return ResolutionsSource(SOURCE_NONE, unbound)
    friction: tuple[str, ...] = ()
    if len(markers) > 1:
        friction = (
            f"multi-marker: {len(markers)} resolution comments found — newest "
            "(last in snapshot order) used; consolidate via /harden-ticket when "
            "convenient",
        )
    return ResolutionsSource(
        f"{COMMENT_SOURCE_PREFIX}{markers[-1]}", (*friction, *unbound)
    )


def discover_resolutions_source(
    resolutions: Sequence[OperatorResolution], observation: TrackerObservation
) -> ResolutionsSource:
    """The round's current resolutions source identity, and its friction.

    A non-empty row list is the identity, so only a new row entry is a delta. It
    does not replace the ticket's own resolutions (:func:`hardening_text`): their
    friction travels with it. Without a row entry the identity is theirs.
    """
    hardening = discover_hardening_resolutions(observation)
    row = operator_resolutions_source(resolutions)
    if row is None:
        return hardening
    return ResolutionsSource(row, hardening.friction)


def hardening_text(observation: TrackerObservation) -> str:
    """The ticket's own binding resolutions verbatim; empty when none binds."""
    section = observation.binding_section
    if section is not None:
        return section
    comment = observation.delivered_comment
    return "" if comment is None else _body(comment)


def join_resolutions(resolutions: Sequence[OperatorResolution], hardening: str) -> str:
    """Every binding resolution a turn gets; empty when there is none.

    The row's entries, oldest first, as ``- Round N:`` lines. Both kinds: the
    ticket's own *hardening* text first, then the row lines, which win.
    """
    ordered = sorted(resolutions, key=lambda entry: entry.round)
    rows = "\n".join(f"- Round {entry.round}: {entry.text}" for entry in ordered)
    if not (hardening and rows):
        return hardening or rows
    return f"{hardening}\n\n{_ROW_WINS_LINE}\n\n{rows}"


def resolutions_section_text(
    resolutions: Sequence[OperatorResolution],
    hardening: str,
    observation: TrackerObservation,
) -> str:
    """The scan prompt's resolutions section: what binds, or why nothing does."""
    joined = join_resolutions(resolutions, hardening)
    if observation.snapshot_read:
        return joined or _NO_RESOLUTIONS
    non_github = observation.declared_non_github
    unread = _UNREAD_TEXT_NON_GITHUB if non_github else _UNREAD_TEXT
    return f"{joined}\n\n{unread}" if joined else unread


def source_observed(source: str, observation: TrackerObservation) -> bool:
    """Whether a ``comment:`` or ``body:`` *source* is positively observed.

    A comment source is observed when that comment is still a bound marker
    comment; a body source when the body's resolutions section is still
    present (whatever its digest) and binds. Absence is never evidence of a change; an
    unobserved round has no marker comments and an empty body.
    """
    if source.startswith(COMMENT_SOURCE_PREFIX):
        comment_id = source.removeprefix(COMMENT_SOURCE_PREFIX)
        return comment_id in observation.marker_comment_ids()
    if source.startswith(BODY_SOURCE_PREFIX):
        return observation.body_binds and body_source(observation.body) is not None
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
    "discover_hardening_resolutions",
    "discover_resolutions_source",
    "hardening_text",
    "is_pipeline_authored",
    "is_pipeline_written",
    "join_resolutions",
    "observe_tracker",
    "resolutions_section_text",
    "source_observed",
    "unbound_line",
]
