"""Decision-park leaves both plan lanes share (RFC 0024 P4 and P8).

The park item builder, the item-id grammar, the ``### Decision park <n>``
heading, the settlement claim model and the attribution of answers to a
stored :class:`~cw.plan_ledger.DecisionPark`. The codex lane's park exit, its
re-emit and its turn-claim attribution stay in :mod:`cw.codex_plan`.

Binding (#4506, Claude lane) attributes a row resolution without a worker
claim. A line *names* an item when it begins, after heading, list and emphasis
markers, with the item's exact id as a whole token; it opens a section that
runs to the next line naming another item. Empty sections attribute nothing,
and differing sections for one item conflict. No prose is interpreted, and
binding does not prove the operator saw the question.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from pydantic import BaseModel, ConfigDict

from cw.gh.issues import RESOLUTIONS_MARKER

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from cw.models.operator_resolution import OperatorResolution
    from cw.plan_ledger import DecisionPark, LedgerFinding, PlanLedger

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
#: What may precede an item name on its line: indent, heading, list and
#: emphasis markers. Single-character repeats only, so a long run of markers
#: cannot backtrack badly.
_LINE_MARKERS: Final = r"[ \t]*(?:(?:[#*_+-]|[0-9]+[.)])[ \t]*)*"
#: What must follow an item name for it to be a whole token.
_NAME_END: Final = r"(?=[*_]*(?:[:)\s]|\.[*_]*(?:\s|$)|$))"
#: A line that names a park item; it ends an advisory finding's section.
_ITEM_LINE: Final = re.compile(rf"{_LINE_MARKERS}(?:{ITEM_ID.pattern}){_NAME_END}")
#: Markers and punctuation between an item name and its answer.
_ANSWER_LEAD: Final = " *_#:.)-"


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


class ParkBinding(NamedTuple):
    """Finding ids the resolutions answer, and those one answers two ways."""

    answered: frozenset[str]
    conflicted: frozenset[str]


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


def _section_text(lines: Sequence[str]) -> str:
    """Comparable section text; ``""`` when it has no letter or digit.

    The resolutions marker is comment metadata, so it is no part of an answer.
    """
    raw = "\n".join(lines).replace(RESOLUTIONS_MARKER, " ")
    text = _one_line(raw).lstrip(_ANSWER_LEAD).casefold()
    return text if any(char.isalnum() for char in text) else ""


def _sections(
    text: str, names: Mapping[str, str], stop: re.Pattern[str] | None = None
) -> dict[str, list[str]]:
    """Finding id to the text of each of its sections in *text*.

    *names* maps each exact item name to its finding id. A line matching
    *stop* that names none of them also ends the open section.
    """
    alternatives = "|".join(map(re.escape, names))
    naming = re.compile(rf"{_LINE_MARKERS}(?P<id>{alternatives}){_NAME_END}")
    found: dict[str, list[list[str]]] = {}
    current: str | None = None
    for line in text.splitlines():
        match = naming.match(line)
        if match is not None:
            finding_id = names[match["id"]]
            if finding_id != current:
                found.setdefault(finding_id, []).append([])
                current = finding_id
            # The name itself is never answer text, so a repeated bare name
            # leaves the section empty.
            found[finding_id][-1].append(line[match.end() :])
        elif stop is not None and stop.match(line):
            current = None
        elif current is not None:
            found[current][-1].append(line)
    return {
        key: [_section_text(part) for part in parts] for key, parts in found.items()
    }


def names_item(text: str, item_id: str) -> bool:
    """Whether *text* answers *item_id* by name: a non-empty section of its own.

    A line that names another park item ends the section. A bare number, or the
    id in the middle of a line, names nothing.
    """
    sections = _sections(text, {item_id: item_id}, stop=_ITEM_LINE)
    return any(sections.get(item_id, ()))


def _deciding(sectioned: Iterable[Mapping[str, Sequence[str]]]) -> ParkBinding:
    """Per finding, the newest non-empty sections decide; input oldest first."""
    conflicted_by_id: dict[str, bool] = {}
    for sections in sectioned:
        for finding_id, texts in sections.items():
            distinct = {text for text in texts if text}
            if distinct:
                conflicted_by_id[finding_id] = len(distinct) > 1
    return ParkBinding(
        frozenset(key for key, bad in conflicted_by_id.items() if not bad),
        frozenset(key for key, bad in conflicted_by_id.items() if bad),
    )


def bind_park_resolutions(
    park: DecisionPark, resolutions: Sequence[OperatorResolution]
) -> ParkBinding:
    """What the resolutions recorded on *park* say about its items (#4506).

    Only a resolution recorded while the row was parked on the park's own
    session, strictly after it parked, is read. It answers the item of a
    one-item park without naming it; on a larger park only the items it
    names, by the printed item id or the ledger finding id.
    """
    names: dict[str, str] = {}
    for number, finding_id in enumerate(park.finding_ids, start=1):
        names[decision_item_id(park.ordinal, number)] = finding_id
        names[finding_id] = finding_id
    bound = [
        entry
        for entry in resolutions
        if park.session_id is not None
        and entry.parked_session_id == park.session_id
        and _utc(entry.recorded_at) > park.parked_at
    ]
    sectioned: list[dict[str, list[str]]] = []
    for entry in sorted(bound, key=lambda r: _utc(r.recorded_at)):
        sections = _sections(entry.text, names)
        if len(park.finding_ids) == 1:
            whole = [_section_text([entry.text])]
            sections.setdefault(park.finding_ids[0], whole)
        sectioned.append(sections)
    return _deciding(sectioned)


def bind_advisory_resolutions(
    ledger: PlanLedger,
    decisions: Sequence[LedgerFinding],
    resolutions: Sequence[OperatorResolution],
) -> ParkBinding:
    """What the resolutions say about advisory-run decisions in no park (#4506).

    Such a decision was never an item of a park comment, so only its exact
    ledger id names it, in a resolution newer than the finding. The id
    carries the lineage, so the session it was recorded on does not matter.
    A reopened decision, or one in the newest park, is never answered here.
    """
    park = ledger.decision_park
    parked = set(park.finding_ids) if park is not None else set()
    raised = {
        record.id: record.advisory_raised_at
        for record in decisions
        if record.advisory_raised_at is not None
        and record.reopen_evidence is None
        and record.id not in parked
    }
    if not raised:
        return ParkBinding(frozenset(), frozenset())
    records = (*ledger.findings, *ledger.carried_obligations)
    names = {record.id: record.id for record in records}
    sectioned: list[dict[str, list[str]]] = []
    for entry in sorted(resolutions, key=lambda r: _utc(r.recorded_at)):
        at = _utc(entry.recorded_at)
        found = _sections(entry.text, names, stop=_ITEM_LINE)
        sectioned.append(
            {
                key: texts
                for key, texts in found.items()
                if key in raised and at > raised[key]
            }
        )
    return _deciding(sectioned)


__all__ = [
    "ALT_OTHER",
    "ITEM_ID",
    "RESOLVE_NEXT_ACTION",
    "ROW_SETTLEMENT_PREFIX",
    "ParkBinding",
    "PlanSettlement",
    "answered_decision_ids",
    "bind_advisory_resolutions",
    "bind_park_resolutions",
    "decision_item_id",
    "decision_items",
    "decision_park_heading",
    "names_item",
    "parse_item_id",
    "parse_time",
    "source_times",
]
