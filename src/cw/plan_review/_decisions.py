"""Decision-park leaves both plan lanes share (RFC 0024 P4 and P8).

The park item builder, the item-id grammar, the ``### Decision park <n>``
heading, the settlement claim model and the attribution of answers to a
stored :class:`~cw.plan_ledger.DecisionPark`. The codex lane's park exit, its
re-emit and its turn-claim attribution stay in :mod:`cw.codex_plan`.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from cw.models.operator_resolution import OperatorResolution
    from cw.plan_ledger import DecisionPark, LedgerFinding

#: The next action of a decision park, as the PLAN contract names it.
RESOLVE_NEXT_ACTION: Final = "user_resolve_ambiguities"
#: The second alternative every decision item offers.
ALT_OTHER: Final = "(b) other: see the resolution text"
#: A settlement source naming a row resolution: ``row:<round>``.
ROW_SETTLEMENT_PREFIX: Final = "row:"
#: An item id: ``A1``/``P1`` (park ordinal 1) or ``R<k>.A1`` (ordinal ``k``).
ITEM_ID: Final = re.compile(
    r"(?:R(?P<round>[0-9]+)\.)?(?P<letter>[AP])(?P<number>[0-9]+)"
)
_NO_SUMMARY: Final = "(no summary)"
_ANSWER_LETTER: Final = "A"


class PlanSettlement(BaseModel):
    """One operator reply transcribed into a settlement token (#3464).

    A claim, never a fact: cw validates every field against the grammar, the
    park comment it computed and the operator-authority sources before it
    writes a ``plan-stage-settled`` line.
    """

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    item_id: str
    token: str
    source: str


def _one_line(text: str) -> str:
    """*text* with every whitespace run collapsed, so it stays one item line."""
    return " ".join(text.split())


def _utc(at: datetime) -> datetime:
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def decision_items(records: Sequence[LedgerFinding]) -> list[dict[str, Any]]:
    """One park item per decision, in ledger order; no finding id in any value."""
    items: list[dict[str, Any]] = []
    for record in records:
        fix = _one_line(record.suggested_fix)
        items.append(
            {
                "question": _one_line(record.summary) or _NO_SUMMARY,
                "plan_assumption": fix,
                "alternatives": [f"(a) {fix}", ALT_OTHER],
                "why_it_matters": _one_line(record.consequence),
                "ticket_evidence": _one_line(record.evidence),
            }
        )
    return items


def decision_park_heading(ordinal: int) -> str:
    """The line that names a decision park's ordinal (#4256).

    It makes each decision park's text distinct, so a re-park with an
    unchanged draft still posts, and settlement attribution reads it to know
    the newest park is this decision park.
    """
    return f"### Decision park {ordinal}"


def parse_item_id(item_id: str) -> tuple[int, str, int] | None:
    """``(park ordinal, letter, number)`` of an item id; ``None`` when not one.

    A bare id (``A1``) is park ordinal 1; ``R<k>.A1`` is ordinal ``k``.
    """
    match = ITEM_ID.fullmatch(item_id)
    if match is None:
        return None
    ordinal = int(match.group("round")) if match.group("round") else 1
    return ordinal, match.group("letter"), int(match.group("number"))


def decision_item_id(ordinal: int, number: int) -> str:
    """The answer item id for item *number* of park *ordinal*.

    Bare ``A<n>`` for ordinal 1, ``R<k>.A<n>`` above, so it round-trips
    through :func:`parse_item_id`.
    """
    item = f"{_ANSWER_LETTER}{number}"
    return item if ordinal == 1 else f"R{ordinal}.{item}"


def parse_time(value: object) -> datetime | None:
    """An ISO-8601 instant, naive values read as UTC; ``None`` when unparsable."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def source_times(
    resolutions: Sequence[OperatorResolution],
    comments: Sequence[Mapping[str, object]],
) -> dict[str, datetime]:
    """Each settlement source's time: ``row:<round>`` and comment ids.

    A naive row time is UTC; a comment whose ``createdAt`` cannot be parsed
    is left out, so a claim from it is not attributable (fail closed).
    """
    times = {
        f"{ROW_SETTLEMENT_PREFIX}{entry.round}": _utc(entry.recorded_at)
        for entry in resolutions
    }
    for comment in comments:
        created = parse_time(comment.get("createdAt"))
        if created is not None:
            times[str(comment["id"])] = created
    return times


def answered_decision_ids(
    park: DecisionPark,
    accepted: Sequence[PlanSettlement],
    times: Mapping[str, datetime],
    newest_body: str | None,
) -> frozenset[str]:
    """The decision ids *accepted* settlements answer for the stored *park*.

    The newest park comment must be this decision park (it carries the
    ``### Decision park <n>`` line); each claim must name an ``A`` item of
    the park's ordinal and number, from a source strictly newer than the
    park.
    """
    heading = decision_park_heading(park.ordinal)
    if newest_body is None or heading not in newest_body.splitlines():
        return frozenset()
    answered: set[str] = set()
    for claim in accepted:
        parsed = parse_item_id(claim.item_id)
        if parsed is None:
            continue
        ordinal, letter, number = parsed
        if letter != _ANSWER_LETTER or ordinal != park.ordinal:
            continue
        if not 1 <= number <= len(park.finding_ids):
            continue
        at = times.get(claim.source)
        if at is not None and at > park.parked_at:
            answered.add(park.finding_ids[number - 1])
    return frozenset(answered)


__all__ = [
    "ALT_OTHER",
    "ITEM_ID",
    "RESOLVE_NEXT_ACTION",
    "ROW_SETTLEMENT_PREFIX",
    "PlanSettlement",
    "answered_decision_ids",
    "decision_item_id",
    "decision_items",
    "decision_park_heading",
    "parse_item_id",
    "parse_time",
    "source_times",
]
