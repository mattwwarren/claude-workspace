"""Validate the PLAN turn's settlement claims and check the deferred stubs (#3464).

The read-only turn transcribes operator replies into closed-vocabulary
settlement tokens (:class:`~cw.plan_review.PlanSettlement`); every
claim is checked here before cw writes a ``plan-stage-settled`` line. A claim
cw cannot verify is unmappable: the item stays open and re-parks, bounded by
the round cap (fail closed).

The park ordinal ``k`` and the open item numbers come from cw-posted park
comments, read from the raw ``snapshot.comments`` (not the trust evaluator,
which drops agent-authored comments): a park comment is ``agent_authored``
and carries :data:`~cw.codex_plan._post.PARK_HEADER`. A park over the comment
cap posts as several comments (``cw.tracker_post.plan_parts``), the first led
by a ``(part 1 of N)`` label: that first part is the park, counted once, and
its continuation parts are joined into the newest park's item text. They are
numbered in snapshot order (the tracker's chronological order, oldest first);
the comment id breaks a tie only between comments with an equal ``created_at``.
Parks with the same text count once, at the last one's position: a retried or
rejected turn that posted its park twice does not move the ordinal.

A decision park (#4256) has its ordinal on the plan ledger, whether or not its
comment reached the ticket. :func:`effective_park_state` reads both, so an
unposted decision park still numbers, shows its items and can be answered. An
answer to one must name the exact item id: nobody could read a bare number on the
ticket.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from itertools import groupby
from typing import TYPE_CHECKING, Final, NamedTuple

from cw.codex_plan._post import PARK_HEADER, render_decision_items
from cw.gh.issues import unlabelled
from cw.plan_fingerprint import settled_line
from cw.plan_ledger import open_decisions
from cw.plan_review import (
    ITEM_ID,
    ROW_SETTLEMENT_PREFIX,
    decision_items,
    decision_park_heading,
    names_item,
    parse_time,
)
from cw.tracker_post import strip_trailing_marker

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence
    from datetime import datetime

    from cw.models.operator_resolution import OperatorResolution
    from cw.plan_ledger import DecisionPark, PlanLedger
    from cw.plan_review import PlanSettlement
    from cw.ticket_snapshot import SnapshotComment, TicketSnapshot

#: The stub text a deferred premise carries until a scan classifies it.
DEFERRED_STUB: Final = "PENDING — agent must supply on next scan"
_DEFERRED_HEADING: Final = "## Deferred Premises"

_ALT_TOKEN = re.compile(r"ALT-(?P<letter>[a-z])")
_NUMBERED_LINE = re.compile(r"^(?P<number>[0-9]+)\. ")


@dataclass(frozen=True)
class ParkState:
    """The park ordinal ``k`` and the newest park comment's body (``None``: none).

    It is also ``None`` when every item of a newer, unposted decision park is
    resolved: no park with items to answer holds the number ``k``.
    *decision_unposted* says the ledger's decision park is not on the ticket.
    *unposted_decision_body* is its text when it is also the newest park; it then
    equals *newest_body*. *highest* is set when an older park has a higher number
    than the newest one: a decision park posted late keeps the number it had.
    *ledger_numbered* says the ledger made ``ordinal`` differ from the count of
    distinct parks on the ticket: one never reached it, or was posted late.
    """

    ordinal: int
    newest_body: str | None
    unposted_decision_body: str | None = None
    decision_unposted: bool = False
    highest: int = 0
    ledger_numbered: bool = False

    @property
    def last_ordinal(self) -> int:
        """The highest park number in use; the next park takes the one after it."""
        return max(self.ordinal, self.highest)

    def item_block(self, number: int) -> str | None:
        """The numbered line ``<number>.`` and its sub-lines; ``None`` if absent."""
        if self.newest_body is None:
            return None
        lines = self.newest_body.splitlines()
        for i, line in enumerate(lines):
            match = _NUMBERED_LINE.match(line)
            if match is None or int(match.group("number")) != number:
                continue
            block = [line]
            for follower in lines[i + 1 :]:
                if _NUMBERED_LINE.match(follower) or follower.startswith("#"):
                    break
                block.append(follower)
            return "\n".join(block)
        return None


def _is_park_comment(comment: SnapshotComment) -> bool:
    """A park's first (or only) comment; its continuation parts carry no header."""
    if not comment.agent_authored:
        return False
    text, index, _ = unlabelled(comment.body)
    return index == 1 and text.startswith(PARK_HEADER)


def _joined_park_body(
    head: SnapshotComment, comments: Sequence[SnapshotComment]
) -> str:
    """The head's body, or the head and its continuation parts joined in order.

    An unlabelled park is returned verbatim. A split park's later parts are the
    agent-authored comments after the head labelled ``(part i of N)`` for the
    next ``i`` of the same ``N``; labels and provenance markers are dropped.
    """
    text, _, total = unlabelled(head.body)
    if total == 1:
        return head.body
    parts = [strip_trailing_marker(text)]
    later = comments[next(i for i, c in enumerate(comments) if c is head) + 1 :]
    for comment in later:
        if not comment.agent_authored:
            continue
        part, index, of = unlabelled(comment.body)
        if of == total and index == len(parts) + 1:
            parts.append(strip_trailing_marker(part))
    return "\n".join(parts)


class _Park(NamedTuple):
    """One distinct park on the ticket: when it was posted, and its whole text."""

    created_at: str
    body: str


def _posted_by(
    comment: SnapshotComment,
    exclude_ids: Collection[str],
    posted_before: datetime | None,
) -> bool:
    """Whether *comment* counts: not excluded, and older than *posted_before*.

    Tracker times carry whole seconds, so the bound is cut to the second. A time
    that cannot be read is no evidence that the comment is new.
    """
    if comment.id in exclude_ids:
        return False
    created = parse_time(comment.created_at)
    if posted_before is None or created is None:
        return True
    return created < posted_before.replace(microsecond=0)


def _posted_parks(
    snapshot: TicketSnapshot | None,
    exclude_ids: Collection[str],
    posted_before: datetime | None,
) -> list[_Park]:
    """The distinct parks of *snapshot*, oldest first."""
    if snapshot is None:
        return []
    heads = [
        comment
        for comment in snapshot.comments
        if _is_park_comment(comment) and _posted_by(comment, exclude_ids, posted_before)
    ]
    by_body: dict[str, _Park] = {}
    for _, run in groupby(heads, key=lambda c: c.created_at):
        for head in sorted(run, key=lambda c: c.id):
            body = _joined_park_body(head, snapshot.comments)
            # Dropped first, so a repeat moves to the last one's position.
            by_body.pop(body, None)
            by_body[body] = _Park(head.created_at, body)
    return list(by_body.values())


def _numbered(parks: Sequence[_Park]) -> ParkState:
    return ParkState(ordinal=len(parks), newest_body=parks[-1].body if parks else None)


def park_state(
    snapshot: TicketSnapshot | None,
    *,
    exclude_ids: Collection[str] = frozenset(),
    posted_before: datetime | None = None,
) -> ParkState:
    """Number the distinct park comments of *snapshot*; ``k`` is the newest's number.

    *exclude_ids* and *posted_before* leave out the parks a turn posted itself.
    """
    return _numbered(_posted_parks(snapshot, exclude_ids, posted_before))


def effective_park_state(
    snapshot: TicketSnapshot | None,
    ledger: PlanLedger | None,
    *,
    exclude_ids: Collection[str] = frozenset(),
    posted_before: datetime | None = None,
) -> ParkState:
    """:func:`park_state`, corrected by the ledger's newest decision park.

    That park keeps the ordinal the ledger gave it, so the item ids printed for it
    stay valid whenever, or whether, it is posted. A scan park posted after the
    decision park was recorded is numbered on from it: the posted count alone is
    short by every decision park that never reached the ticket, and would give the
    new park an ordinal whose items are already settled.
    """
    parks = _posted_parks(snapshot, exclude_ids, posted_before)
    state = _ledger_corrected(parks, ledger)
    return replace(state, ledger_numbered=state.ordinal != len(parks))


def _ledger_corrected(parks: Sequence[_Park], ledger: PlanLedger | None) -> ParkState:
    """The state of the posted *parks* under *ledger*'s newest decision park."""
    base = _numbered(parks)
    decision = ledger.decision_park if ledger is not None else None
    if ledger is None or decision is None:
        return base
    heading = decision_park_heading(decision.ordinal)
    others = [park for park in parks if heading not in park.body.splitlines()]
    times = [parse_time(park.created_at) for park in others]
    later = sum(at is not None and at > decision.parked_at for at in times)
    if base.newest_body is not None and heading in base.newest_body.splitlines():
        highest = max(base.ordinal, decision.ordinal + later)
        return ParkState(
            decision.ordinal,
            base.newest_body,
            highest=highest if highest > decision.ordinal else 0,
        )
    if len(others) < len(parks):
        return ParkState(decision.ordinal + later, base.newest_body)
    return _not_on_ticket(base, ledger, decision, later)


def _not_on_ticket(
    base: ParkState, ledger: PlanLedger, decision: DecisionPark, later: int
) -> ParkState:
    """The state under a *decision* park that no posted park is a copy of.

    *later* counts the parks posted since it was recorded.
    """
    # Every record, not only the open ones: the item numbers are positional.
    records = {r.id: r for r in (*ledger.findings, *ledger.carried_obligations)}
    if any(finding_id not in records for finding_id in decision.finding_ids):
        return base
    still_open = {record.id for record in open_decisions(ledger)}
    if not still_open.intersection(decision.finding_ids):
        # Answered: nothing to show, but the ordinal never goes back. An older
        # posted park's items must not pass for this ordinal's.
        newest = base.newest_body if later else None
        return ParkState(decision.ordinal + later, newest)
    if later:
        return ParkState(
            decision.ordinal + later, base.newest_body, decision_unposted=True
        )
    items = decision_items([records[finding_id] for finding_id in decision.finding_ids])
    body = render_decision_items(items, decision.ordinal)
    return ParkState(
        decision.ordinal, body, unposted_decision_body=body, decision_unposted=True
    )


@dataclass(frozen=True)
class SettleOutcome:
    """The accepted claims (in order) and each rejected claim with its reason."""

    accepted: tuple[PlanSettlement, ...] = ()
    rejected: tuple[tuple[PlanSettlement, str], ...] = ()

    def settled_entries(self) -> tuple[str, ...]:
        """The ``<item id>: <token>`` values of the new ``plan-stage-settled`` lines."""
        return tuple(f"{s.item_id}: {s.token}" for s in self.accepted)

    def evidence(self) -> dict[str, object] | None:
        """``{comment_id, items}`` for ``resolution_evidence``; ``None`` if none.

        ``comment_id`` is the distinct sources joined with ``,`` in
        first-appearance order (a comment id, or ``row:<N>``).
        """
        if not self.accepted:
            return None
        sources = list(dict.fromkeys(s.source for s in self.accepted))
        return {
            "comment_id": ",".join(sources),
            "items": [s.item_id for s in self.accepted],
        }

    def friction(self, park_ordinal: int) -> list[str]:
        """One line per accepted item, one tally line for any rejections."""
        lines = [
            f"plan-stage item settled: {s.item_id} → {s.token} — round {park_ordinal}"
            for s in self.accepted
        ]
        if self.rejected:
            detail = "; ".join(f"{s.item_id}: {why}" for s, why in self.rejected)
            lines.append(
                f"plan-stage settlements unmappable: {len(self.rejected)} ({detail})"
            )
        return lines


def _settled_ids(settled: Sequence[str]) -> set[str]:
    return {entry.partition(": ")[0] for entry in settled}


def _grammar_rejection(
    claim: PlanSettlement, match: re.Match[str], park: ParkState
) -> str | None:
    """Why *claim*'s id and token fail the grammar or the park ordinal."""
    expected = None if park.ordinal == 1 else str(park.ordinal)
    if match.group("round") != expected:
        return f"round qualifier is not park ordinal {park.ordinal}"
    try:
        settled_line(claim.item_id, claim.token)
    except ValueError:
        return "not a settled-line token for this id"
    return None


def _context_rejection(
    claim: PlanSettlement,
    match: re.Match[str],
    park: ParkState,
    settled_ids: Collection[str],
    sources: Mapping[str, str],
) -> str | None:
    """Why *claim* fails against the park comment, the draft or the sources."""
    block = park.item_block(int(match.group("number")))
    if block is None:
        return "item absent from the park comment"
    alt = _ALT_TOKEN.fullmatch(claim.token)
    if alt is not None and f"({alt.group('letter')})" not in block:
        return "alternative absent from the item"
    if claim.item_id in settled_ids:
        return "already settled"
    if claim.source not in sources:
        return "unknown source"
    if park.unposted_decision_body is not None and not names_item(
        sources[claim.source], claim.item_id
    ):
        return "the park is not on the ticket and the source does not name the item id"
    return None


def _rejection(
    claim: PlanSettlement,
    park: ParkState,
    settled_ids: Collection[str],
    sources: Mapping[str, str],
) -> str | None:
    """Why *claim* is unmappable, or ``None`` when cw accepts it."""
    if park.ordinal == 0:
        return "no park comment"
    match = ITEM_ID.fullmatch(claim.item_id)
    if match is None:
        return "not an item id"
    return _grammar_rejection(claim, match, park) or _context_rejection(
        claim, match, park, settled_ids, sources
    )


def settlement_sources(
    resolutions: Sequence[OperatorResolution],
    comments: Sequence[Mapping[str, object]],
) -> dict[str, str]:
    """Each source a settlement may name, with its text: ``row:<round>`` or a comment.

    *comments* are the binding resolutions comments the round observed.
    """
    sources = {f"{ROW_SETTLEMENT_PREFIX}{r.round}": r.text for r in resolutions}
    for comment in comments:
        body = comment.get("body")
        sources[str(comment["id"])] = body if isinstance(body, str) else ""
    return sources


def validate_settlements(
    claims: Sequence[PlanSettlement],
    *,
    park: ParkState,
    settled: Sequence[str],
    sources: Mapping[str, str],
) -> SettleOutcome:
    """Accept the claims cw can verify; the rest are unmappable.

    *settled* is the draft's existing ``<item id>: <token>`` entries and
    *sources* the texts a claim may name (:func:`settlement_sources`). The text
    is read only against an unposted decision park. A claim repeating an id
    accepted earlier in the same turn is rejected.
    """
    seen = _settled_ids(settled)
    accepted: list[PlanSettlement] = []
    rejected: list[tuple[PlanSettlement, str]] = []
    for claim in claims:
        why = _rejection(claim, park, seen, sources)
        if why is None:
            accepted.append(claim)
            seen.add(claim.item_id)
        else:
            rejected.append((claim, why))
    return SettleOutcome(accepted=tuple(accepted), rejected=tuple(rejected))


def unresolved_stubs(plan_text: str) -> list[str]:
    """The ``## Deferred Premises`` lines still carrying :data:`DEFERRED_STUB`."""
    stubs: list[str] = []
    in_section = False
    for line in plan_text.splitlines():
        if line.startswith("## "):
            in_section = line.strip() == _DEFERRED_HEADING
            continue
        if in_section and DEFERRED_STUB in line:
            stubs.append(line.strip())
    return stubs


__all__ = [
    "DEFERRED_STUB",
    "ParkState",
    "SettleOutcome",
    "effective_park_state",
    "park_state",
    "settlement_sources",
    "unresolved_stubs",
    "validate_settlements",
]
