"""The one trust evaluator for ticket-snapshot comments (RFC 0019 T2 R3, #3712).

Every comment-binding reader on the codex lanes (operator comment text, voided
findings and settle markers, constraints, the approved plan) asks
:func:`bound_comments` which comments of a snapshot it may read for its
:class:`Purpose`. The answer is returned in the legacy GitHub comment-dict
shape ``{id, body, author: {login}, createdAt}`` so the existing parsers run
unchanged; ``author.login`` carries the display ``author``, never ``author_id``.

The pre-flight resolutions comment, the prohibitions read from it and the issue
body share one author rule (RFC 0028 C1a, #4653), the same on every tracker and for
every purpose that reads them (:attr:`Purpose.PREFLIGHT_RESOLUTIONS`,
:attr:`Purpose.CONSTRAINTS`, :func:`body_reason`). The comment carries the
resolutions marker, is not agent-authored, not written by the pipeline and not
``author_conflict``-flagged. On a ticket read through ``gh`` its author must be an
owner, member or collaborator of the repository, as GitHub reports it; an unknown
association binds nothing. Any commenter qualifies only when the context positively
says the tracker is a declared non-GitHub one
(:attr:`SnapshotContext.declared_non_github`), so a default context binds nothing.
``operator_ids`` and the operator login are not read. The newest one, the last in
snapshot order, wins.

Every other purpose has two rule sets, chosen by :attr:`SnapshotContext.github`
(``resolve_tracker`` equals ``github-issues``; an unset tracker is NOT GitHub):

- GitHub: today's rules, byte-compatible. ``operator_ids`` are read only for
  :attr:`Purpose.APPROVAL_COMMENT` (an entry is the commenter's login,
  casefolded); every other purpose ignores them, and its login compares are
  exact.
- Every other tracker ("MCP"): a comment binds only when its ``author_id`` is
  non-blank, is one of ``operator_ids`` (casefolded at evaluation), and the
  comment is not ``author_conflict``-flagged. Empty ``operator_ids`` binds
  nothing (fail closed).

:attr:`Purpose.APPROVAL_COMMENT` (a plan-approval token, #3465) is identity-bound
on both rule sets: a comment binds only when its ``author_id`` is non-blank, is in
``operator_ids`` (casefolded), is not ``author_conflict``-flagged or agent-authored,
and has a non-blank body, so on GitHub too a drive-by commenter cannot approve.

A comment a session reported posting (``cw.posted_comments``, #4598) grants
nothing, whoever its author is: a claimed id never binds as an approval on either
rule set, nor for voided and settle text off GitHub (GitHub binds those from every
comment, marked or not). An unresolved claim on a ticket read through ``gh``
(:attr:`SnapshotContext.applies_claim_hold`) could name any comment, so while one
is held no approval comment binds. Operator text, constraints and the
plan of record ignore claims: those reads also carry objections, and a claim must
never remove one. :attr:`Purpose.OPERATOR_GRANT` is operator text read as a grant:
the same rules, but a claimed id never binds and a held claim binds none. Nor does
either bind as :attr:`Purpose.PREFLIGHT_RESOLUTIONS`.

:func:`binding_reason` is the one predicate chain; :func:`bound_comments` keeps the
comments whose reason is :attr:`BindReason.BOUND`.

Snapshot order is oldest first, as the tracker returned it (the stdin
document is documented oldest-first). On MCP, "newest" means the LAST
qualifying comment in that order, never a string ``max`` over ``created_at``.
The ``minimized`` field is never consulted.

``agent_authored`` is computed by cw from each body. The model-reported
``author_id`` is trusted on MCP trackers by design (D-D3); a consistently
wrong id on a new comment is not detected here.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from cw.bindings_block import reads_through_gh
from cw.gh import _PLAN_MARKER
from cw.gh.issues import (
    RESOLUTIONS_MARKER,
    has_pipeline_header,
    is_plan_of_record,
)
from cw.operator_identity import resolve_operator_login
from cw.ticket_snapshot._refresh import is_github, read_for_stage, snapshot_for_stage

if TYPE_CHECKING:
    from collections.abc import Callable, Collection
    from pathlib import Path

    from cw.models import ClientConfig, TicketTask
    from cw.ticket_snapshot._models import SnapshotComment, TicketSnapshot
    from cw.ticket_snapshot._refresh import CourierFetch

    #: ``resolve(task, stage)``: the snapshot a stage binds against, or None.
    SnapshotResolver = Callable[[TicketTask, str], TicketSnapshot | None]


class Purpose(StrEnum):
    """What a reader binds a comment for; each has its own row in the table."""

    OPERATOR_TEXT = "operator_text"
    VOIDED_AND_SETTLE = "voided_and_settle"
    CONSTRAINTS = "constraints"
    APPROVED_PLAN = "approved_plan"
    #: A plan-approval comment token (#3465): identity-bound on both rule sets.
    APPROVAL_COMMENT = "approval_token"
    #: Operator text read as a grant (resolutions, answers, waivers): the
    #: OPERATOR_TEXT rules, minus what a session reported posting.
    OPERATOR_GRANT = "operator_grant"
    #: The one binding pre-flight resolutions comment (#4653).
    PREFLIGHT_RESOLUTIONS = "preflight_resolutions"


_OPERATOR_TEXT_PURPOSES = frozenset({Purpose.OPERATOR_TEXT, Purpose.OPERATOR_GRANT})
#: Purposes a reported comment never binds for, and an unresolved report holds.
_CLAIM_HELD_PURPOSES = frozenset(
    {Purpose.APPROVAL_COMMENT, Purpose.OPERATOR_GRANT, Purpose.PREFLIGHT_RESOLUTIONS}
)
#: Purposes that read the resolutions comment, under its one author rule.
_RESOLUTIONS_PURPOSES = frozenset({Purpose.PREFLIGHT_RESOLUTIONS, Purpose.CONSTRAINTS})
#: The GitHub author associations whose resolutions may direct a run.
TRUSTED_AUTHOR_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


class BindReason(StrEnum):
    """Why a comment binds or not for one purpose (a closed set)."""

    BOUND = "bound"
    AUTHOR_CONFLICT = "author_conflict"
    AUTHOR_ID_MISSING = "author_id_missing"
    NO_OPERATOR_IDS = "no_operator_ids"
    AUTHOR_NOT_OPERATOR = "author_not_operator"
    AGENT_AUTHORED = "agent_authored"
    BODY_BLANK = "body_blank"
    NOT_PLAN_OF_RECORD = "not_plan_of_record"
    LOGIN_UNRESOLVED = "login_unresolved"
    NOT_PLAN_AUTHOR = "not_plan_author"
    CLAIM_HELD = "claim_held"
    CLAIMED = "claimed"
    NOT_RESOLUTIONS = "not_resolutions"
    PIPELINE_WRITTEN = "pipeline_written"
    #: GitHub says the author is not an owner, member or collaborator.
    AUTHOR_UNTRUSTED = "author_untrusted"
    #: No association is recorded, or nothing says which tracker this is.
    ASSOCIATION_UNKNOWN = "association_unknown"
    #: Reported by the trust report when the row's claims could not be read;
    #: :func:`binding_reason` never returns it.
    UNDETERMINED = "undetermined"


@dataclass(frozen=True)
class SnapshotContext:
    """Per-client trust inputs plus how a stage obtains its snapshot.

    The default is fail-closed: not GitHub, no operator ids, no login, and a
    resolver that reads the current row's snapshot without refreshing.
    """

    operator_ids: tuple[str, ...] = ()
    operator_login: str | None = None
    github: bool = False
    resolve: SnapshotResolver = read_for_stage
    #: ``reads_through_gh`` of the client; None (no client) follows *github*.
    holds_claims: bool | None = None

    @property
    def applies_claim_hold(self) -> bool:
        """True where an unresolved claim holds comment grants."""
        return self.github if self.holds_claims is None else self.holds_claims

    @property
    def declared_non_github(self) -> bool:
        """True only for a client whose declared tracker is not GitHub.

        An unset tracker is read through ``gh``, and a default context leaves
        ``holds_claims`` None: neither says who can comment on the ticket.
        """
        return self.holds_claims is False and not self.github

    @property
    def comments_readable(self) -> bool:
        """True when a present snapshot's comments can bind at all."""
        return self.github or bool(self.operator_ids)


DEFAULT_SNAPSHOT_CONTEXT = SnapshotContext()


def context_for_client(
    client: ClientConfig,
    worktree: Path,
    *,
    resolve_login: bool,
    refresh: bool = False,
    courier: CourierFetch | None = None,
) -> SnapshotContext:
    """Build *client*'s context; ``refresh`` makes ``resolve`` refresh per call.

    *courier* (#3760) is the MCP refresh turn a non-GitHub refresh uses; it is
    consulted only inside the refresh, so ``refresh=False`` ignores it.

    ``operator_login`` is resolved only when asked (``gh api user`` stays
    lazy). The GitHub test is the exact ``resolve_tracker`` equality.
    """
    tickets = client.bindings.tickets
    ids = tuple(tickets.operator_ids) if tickets is not None else ()
    resolve: SnapshotResolver = read_for_stage
    if refresh:

        def resolve(task: TicketTask, stage: str) -> TicketSnapshot | None:
            return snapshot_for_stage(
                task, client, worktree, stage=stage, courier=courier
            )

    return SnapshotContext(
        operator_ids=ids,
        operator_login=resolve_operator_login(client) if resolve_login else None,
        github=is_github(client),
        resolve=resolve,
        holds_claims=reads_through_gh(client),
    )


def _legacy(comment: SnapshotComment) -> dict[str, object]:
    author = {"login": comment.author} if comment.author is not None else None
    return {
        "id": comment.id,
        "body": comment.body,
        "author": author,
        "createdAt": comment.created_at,
    }


def _identity_reason(comment: SnapshotComment, ctx: SnapshotContext) -> BindReason:
    """Predicate M: a non-blank ``author_id`` in ``operator_ids``, not conflicted."""
    author_id = comment.author_id
    if comment.author_conflict:
        return BindReason.AUTHOR_CONFLICT
    if author_id is None or not author_id.strip():
        return BindReason.AUTHOR_ID_MISSING
    if not ctx.operator_ids:
        return BindReason.NO_OPERATOR_IDS
    if author_id.casefold() not in {entry.casefold() for entry in ctx.operator_ids}:
        return BindReason.AUTHOR_NOT_OPERATOR
    return BindReason.BOUND


def _text_reason(comment: SnapshotComment) -> BindReason:
    """Operator prose: not agent-authored, and it says something."""
    if comment.agent_authored:
        return BindReason.AGENT_AUTHORED
    if not comment.body.strip():
        return BindReason.BODY_BLANK
    return BindReason.BOUND


def _approval_reason(comment: SnapshotComment, ctx: SnapshotContext) -> BindReason:
    """An approval token binds only from an operator identity, on either rule set.

    The GitHub rules otherwise let any non-agent commenter bind OPERATOR_TEXT,
    so an approval must not ride that binding (#3465 R3).
    """
    identity = _identity_reason(comment, ctx)
    return _text_reason(comment) if identity is BindReason.BOUND else identity


def _github_reason(
    comment: SnapshotComment, purpose: Purpose, gh_login: str | None
) -> BindReason:
    if purpose in _OPERATOR_TEXT_PURPOSES:
        return _text_reason(comment)
    if purpose is Purpose.APPROVED_PLAN:
        if _PLAN_MARKER not in comment.body:
            return BindReason.NOT_PLAN_OF_RECORD
        if gh_login is None:
            return BindReason.LOGIN_UNRESOLVED
        if comment.author_id != gh_login:
            return BindReason.NOT_PLAN_AUTHOR
    # Voided/settle bodies: every comment.
    return BindReason.BOUND


def _mcp_reason(
    comment: SnapshotComment, purpose: Purpose, ctx: SnapshotContext
) -> BindReason:
    identity = _identity_reason(comment, ctx)
    if identity is not BindReason.BOUND:
        return identity
    if purpose is Purpose.APPROVED_PLAN:
        # The agent marker is ignored for a plan of record (B8).
        marked = _PLAN_MARKER in comment.body
        return BindReason.BOUND if marked else BindReason.NOT_PLAN_OF_RECORD
    if purpose in _OPERATOR_TEXT_PURPOSES:
        return _text_reason(comment)
    return BindReason.AGENT_AUTHORED if comment.agent_authored else BindReason.BOUND


def _association_reason(association: str | None, ctx: SnapshotContext) -> BindReason:
    """Whether an author with *association* may direct a run on *ctx*'s tracker."""
    if ctx.declared_non_github:
        return BindReason.BOUND
    read_through_gh = ctx.github or ctx.applies_claim_hold
    if association is None or not read_through_gh:
        return BindReason.ASSOCIATION_UNKNOWN
    if association not in TRUSTED_AUTHOR_ASSOCIATIONS:
        return BindReason.AUTHOR_UNTRUSTED
    return BindReason.BOUND


def _resolutions_reason(comment: SnapshotComment, ctx: SnapshotContext) -> BindReason:
    """The one author rule of the resolutions comment, claims left out."""
    if RESOLUTIONS_MARKER not in comment.body:
        return BindReason.NOT_RESOLUTIONS
    if comment.agent_authored:
        return BindReason.AGENT_AUTHORED
    if has_pipeline_header(comment.body) or is_plan_of_record(comment.body):
        return BindReason.PIPELINE_WRITTEN
    if comment.author_conflict:
        return BindReason.AUTHOR_CONFLICT
    return _association_reason(comment.author_association, ctx)


def _claims_deny(purpose: Purpose, ctx: SnapshotContext) -> bool:
    """Whether a claimed id is refused for *purpose* under *ctx*'s rules."""
    return purpose in _CLAIM_HELD_PURPOSES or (
        purpose is Purpose.VOIDED_AND_SETTLE and not ctx.github
    )


def binding_reason(
    comment: SnapshotComment,
    ctx: SnapshotContext,
    purpose: Purpose,
    *,
    claimed_ids: Collection[str],
    claim_hold: bool,
    gh_login: str | None = None,
) -> BindReason:
    """Why *comment* does or does not bind for *purpose*; ``BOUND`` when it does.

    The first failing check is named. What the comment itself is comes before
    what a session reported, so a claim reason means the comment qualified
    otherwise. The other arguments are those of :func:`bound_comments`.
    """
    if purpose is Purpose.APPROVAL_COMMENT:
        reason = _approval_reason(comment, ctx)
    elif purpose in _RESOLUTIONS_PURPOSES:
        reason = _resolutions_reason(comment, ctx)
    elif ctx.github:
        reason = _github_reason(comment, purpose, gh_login)
    else:
        reason = _mcp_reason(comment, purpose, ctx)
    if reason is not BindReason.BOUND:
        return reason
    if purpose in _CLAIM_HELD_PURPOSES and ctx.applies_claim_hold and claim_hold:
        return BindReason.CLAIM_HELD
    if _claims_deny(purpose, ctx) and comment.id in claimed_ids:
        return BindReason.CLAIMED
    return BindReason.BOUND


def bound_comments(
    snapshot: TicketSnapshot | None,
    ctx: SnapshotContext,
    purpose: Purpose,
    *,
    claimed_ids: Collection[str],
    claim_hold: bool,
    gh_login: str | None = None,
) -> list[dict[str, object]]:
    """The comments of *snapshot* that may bind for *purpose*, oldest first.

    *claimed_ids* and *claim_hold* are the row's ``cw.posted_comments`` values.
    Both are required, so no reader can forget them; they change the approval,
    the operator-grant, the pre-flight-resolutions and the off-GitHub voided
    purposes only (see the module docstring).

    *gh_login* is the current gh identity, consulted only for the GitHub
    approved-plan rule. A None snapshot binds nothing.
    """
    if snapshot is None:
        return []
    return [
        _legacy(comment)
        for comment in snapshot.comments
        if binding_reason(
            comment,
            ctx,
            purpose,
            claimed_ids=claimed_ids,
            claim_hold=claim_hold,
            gh_login=gh_login,
        )
        is BindReason.BOUND
    ]


def unbound_resolutions(
    snapshot: TicketSnapshot,
    ctx: SnapshotContext,
    purpose: Purpose,
    *,
    claimed_ids: Collection[str],
    claim_hold: bool,
) -> list[tuple[SnapshotComment, BindReason]]:
    """Each marker-bearing comment that does not bind for *purpose*, and why."""
    pairs = [
        (
            comment,
            binding_reason(
                comment, ctx, purpose, claimed_ids=claimed_ids, claim_hold=claim_hold
            ),
        )
        for comment in snapshot.comments
        if RESOLUTIONS_MARKER in comment.body
    ]
    return [(c, reason) for c, reason in pairs if reason is not BindReason.BOUND]


def body_reason(snapshot: TicketSnapshot | None, ctx: SnapshotContext) -> BindReason:
    """Why a resolutions section in the issue body does or does not bind.

    The author's association alone decides; whether the body carries a section
    is the reader's to check. With no snapshot only a declared non-GitHub
    tracker's body binds, where a turn reads the body itself.
    """
    association = None if snapshot is None else snapshot.author_association
    return _association_reason(association, ctx)


def body_binds(snapshot: TicketSnapshot | None, ctx: SnapshotContext) -> bool:
    """Whether a resolutions section in the issue body binds."""
    return body_reason(snapshot, ctx) is BindReason.BOUND


def approved_plan_text(
    snapshot: TicketSnapshot | None,
    ctx: SnapshotContext,
    *,
    gh_login: str | None = None,
) -> str | None:
    """Return the last trusted approved-plan body, or ``None``.

    This is the single body-selection seam for plan recovery and local plan
    fetching. ``gh_login`` is supplied by callers that already have the
    current GitHub identity; MCP binding never needs it.
    """
    # Why: a plan of record is posted by a session, so it binds whoever reports
    # having posted it; claims do not apply.
    comments = bound_comments(
        snapshot,
        ctx,
        Purpose.APPROVED_PLAN,
        claimed_ids=frozenset(),
        claim_hold=False,
        gh_login=gh_login,
    )
    body = comments[-1]["body"] if comments else None
    return body if isinstance(body, str) else None
