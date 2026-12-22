"""Doc pins for the RFC 0026 decision records (#4447).

ADR-0026 (D-2, human merge), ADR-0027 (D-3, training) and ADR-0028 (D-1, one
dispatcher) are cited by the tickets that implement them, so these tests hold
the load-bearing sentences, the index, the ARCHITECTURE.md entries, the RFC's
ticket graph and the links together. Nothing here reads GitHub.
"""

from __future__ import annotations

import re

import pytest

from cw.sprint import parse_rfc
from tests._shared.workflow_text import _REPO_ROOT, _norm, _section_between

_ADR_0012 = "0012-cw-never-grants-github-review-approvals.md"
_ADR_0020 = "0020-the-operator-is-the-orchestrator-session.md"
_ADR_0026 = "0026-new-pr-workflows-leave-merging-to-a-human.md"
_ADR_0027 = "0027-training-approvals-apply-once-and-the-dispatcher-enforces-stops.md"
_ADR_0028 = "0028-one-dispatcher-per-state-directory.md"
_NEW_ADRS = (_ADR_0026, _ADR_0027, _ADR_0028)
_RFC = "docs/rfcs/0026-guided-autonomy.md"
_ROADMAP = "docs/roadmap-2.0.md"
_RELATIONS = "## Relation to other ADRs"
_ADR_LINK_RE = re.compile(r"\]\(([^)#]*\d{4}-[^)#]+\.md)\)")


def _read(relpath: str) -> str:
    path = _REPO_ROOT / relpath
    assert path.is_file(), f"{relpath} does not exist"
    return path.read_text(encoding="utf-8")


def _adr(name: str) -> str:
    return _read(f"docs/adr/{name}")


@pytest.mark.parametrize(
    ("name", "enforced_by"),
    [
        (_ADR_0026, ("#4419", "#4424", "tests/test_prep_pr_finalize.py")),
        (_ADR_0027, ("#4420", "#4423", "#4424", "TestApproveTicketLockedForceHold")),
        (_ADR_0028, ("tests/test_dispatch_loop_lock.py",)),
    ],
)
def test_adr_is_accepted_and_names_its_enforcement(
    name: str, enforced_by: tuple[str, ...]
) -> None:
    text = _adr(name)
    assert "\n**Status:** Accepted\n" in text
    assert "**Driven by:** #4447" in text
    heading = "## Current state and enforcement"
    assert heading in text
    section = _section_between(text, heading)
    for needle in enforced_by:
        assert needle in section, needle


@pytest.mark.parametrize("name", _NEW_ADRS)
def test_adr_is_indexed(name: str) -> None:
    assert f"| [{name[:4]}]({name}) |" in _adr("README.md")


@pytest.mark.parametrize("name", _NEW_ADRS)
@pytest.mark.parametrize("related", ["0005", "0011", "0012", "0014", "0019", "0020"])
def test_adr_states_its_relation_to_each_named_adr(name: str, related: str) -> None:
    text = _adr(name)
    assert _RELATIONS in text
    assert f"ADR-{related}" in _section_between(text, _RELATIONS)


@pytest.mark.parametrize(
    ("name", "needles"),
    [
        (
            _ADR_0026,
            (
                "Where a repository has not opted into unattended merge, a PR left "
                "open by a new PR workflow is merged only by a human. Neither the "
                "orchestrator session nor the pipeline merges it. The orchestrator "
                "keeps its ADR-0020 authority over routine in-scope gates.",
                "Opting in is a separate, explicit, per-repository decision by the "
                "owner. Unattended merge is never a default.",
                "Relaxing a stage stop or stage approval never changes merge settings",
                "## Applies to new setups only",
                "This decision is not retroactive.",
                "Repositories with an existing explicit `pr.auto_merge` choice keep "
                "current behavior.",
                "This repository also keeps current behavior",
                "is unchanged. cw never grants a GitHub review approval",
            ),
        ),
        (
            _ADR_0027,
            (
                "One approval must release one stop, for one ticket and one stage.",
                "only after a complete guided run",
                "must be enforced by the dispatcher",
                "extends ADR-0020 decision item 2",
                "the orchestrator notifies the human and does not approve or release "
                "them",
                "No automatic recipe releases a human hold.",
            ),
        ),
        (
            _ADR_0028,
            (
                "At most one dispatch loop holds a `STATE_DIR`",
                "D-1 coverage verdict: ADR-0005 and ADR-0019 do not cover it.",
                "The operating session, including the orchestrator, may pass it",
                "A headless worker, timer, supervisor or recipe never does.",
            ),
        ),
    ],
)
def test_adr_carries_its_load_bearing_text(name: str, needles: tuple[str, ...]) -> None:
    text = _norm(_adr(name))
    for needle in needles:
        assert needle in text, needle


def test_adr_0020_changes_only_on_its_status_line() -> None:
    text = _adr(_ADR_0020)
    status = text.splitlines()[2]
    assert status.startswith("**Status:** Accepted")
    assert f"Amended by [ADR-0026]({_ADR_0026})" in status
    assert f"Amended by [ADR-0027]({_ADR_0027})" in status
    body = text[text.index("## Decision") :]
    assert "0026" not in body
    assert "0027" not in body
    assert "Nothing in the pipeline may require a human to *run* a command" in _norm(
        body
    )


def test_adr_0012_is_not_amended() -> None:
    assert "Amended by" not in _adr(_ADR_0012)


@pytest.mark.parametrize(
    ("start", "end", "needles"),
    [
        (
            "## §7 Principles",
            "## §8 Anti-patterns",
            (
                "18. A new PR workflow leaves its PR open with auto-merge off",
                "19. A queue stage stop must be enforced by the dispatcher",
                "20. A training approval must apply once and change no setting",
                "21. One dispatch loop serves a state directory",
                *(f"docs/adr/{name}" for name in _NEW_ADRS),
            ),
        ),
        (
            "## §8 Anti-patterns",
            "## Reference Table",
            (
                "18. Silently enabling auto-merge while relaxing a stage stop",
                "19. Enforcing a dispatcher stop only in a skill",
                "20. Persisting a training approval as a setting",
                "21. A dispatcher per client",
                *(f"docs/adr/{name}" for name in _NEW_ADRS),
            ),
        ),
    ],
)
def test_architecture_carries_items_18_to_21(
    start: str, end: str, needles: tuple[str, ...]
) -> None:
    text = _read("ARCHITECTURE.md")
    assert start in text
    assert end in text
    section = _norm(_section_between(text, start, end))
    for needle in needles:
        assert needle in section, needle


@pytest.mark.parametrize(
    ("code", "wave", "depends_on"),
    [
        ("S3", 0, []),
        ("S4", 0, []),
        ("A5", 5, ["S3", "S4", "B1", "B2", "B3", "B4", "A2"]),
        ("A1", 1, ["S1", "S3"]),
        ("B1", 1, ["S1", "S3", "S4"]),
        ("B2", 2, ["B1", "S3", "S4"]),
        ("B3", 3, ["A2", "B2", "S3"]),
        ("B4", 1, ["S1", "S4"]),
        ("A4", 5, ["A3", "A5"]),
    ],
)
def test_rfc_ticket_graph_matches_the_milestone(
    code: str, wave: int, depends_on: list[str]
) -> None:
    tickets = {ticket.code: ticket for ticket in parse_rfc(_read(_RFC)).tickets}
    assert code in tickets
    assert tickets[code].wave == wave
    assert tickets[code].depends_on == depends_on


@pytest.mark.parametrize(
    ("decision", "name"),
    [("D-1", _ADR_0028), ("D-2", _ADR_0026), ("D-3", _ADR_0027)],
)
def test_rfc_decision_links_its_adr(decision: str, name: str) -> None:
    assert f"(../adr/{name})" in parse_rfc(_read(_RFC)).decisions[decision]


def test_rfc_footer_and_phasing_list_the_conformance_tickets() -> None:
    text = _read(_RFC)
    footer = _section_between(text, "## Issues")
    for entry in ("S3 #4447", "S4 #4448", "A5 #4449"):
        assert entry in footer, entry
    phasing = _section_between(text, "## Phasing")
    assert "| 0 | S1, S2, S3, S4 |" in phasing
    assert "| 5 | A4, A5 |" in phasing


@pytest.mark.parametrize("name", _NEW_ADRS)
def test_roadmap_cites_each_adr(name: str) -> None:
    assert f"(adr/{name})" in _read(_ROADMAP)


@pytest.mark.parametrize(
    "relpath",
    [_RFC, _ROADMAP, "docs/adr/README.md"]
    + [f"docs/adr/{name}" for name in (_ADR_0020, *_NEW_ADRS)],
)
def test_adr_links_resolve(relpath: str) -> None:
    targets = _ADR_LINK_RE.findall(_read(relpath))
    assert targets
    folder = (_REPO_ROOT / relpath).parent
    for target in targets:
        assert (folder / target).is_file(), target
