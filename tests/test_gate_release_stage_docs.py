"""Doc guards: each stage names a gate-recipe release in its own comment (#4605).

A gate recipe releases a plan or review gate with no person present. cw records
the release on the row and posts nothing, so the ticket shows it only because
the next claude-native stage reads ``queue_metadata.gate_releases`` and says so.
"""

from __future__ import annotations

import re

import pytest

from cw.models.gate_release import GATE_RELEASES_KEY, GateRelease
from tests._shared.workflow_text import _cmd

_WIRE_KEY = f"queue_metadata.{GATE_RELEASES_KEY}"

_SITES = [
    pytest.param("auto-dev-plan.md", "plan.gate-release-mention", "plan", id="plan"),
    pytest.param("auto-dev-impl.md", "impl.gate-release-mention", "plan", id="impl"),
    pytest.param(
        "auto-dev-finalize.md", "finalize.gate-release-mention", "review", id="finalize"
    ),
]

_TAG = re.compile(r"<!-- el(?:-begin|-end)?: ")


def _element(doc: str, element_id: str) -> str:
    """The element's text, whitespace-normalised, up to the next element tag."""
    _, _, rest = _cmd(doc, raw=True).partition(f"<!-- el: {element_id} -->")
    assert rest, f"{doc} has no element {element_id}"
    tag = _TAG.search(rest)
    return " ".join(rest[: tag.start() if tag else None].split())


@pytest.mark.parametrize(("doc", "element_id", "from_stage"), _SITES)
def test_stage_doc_names_the_release_of_the_gate_just_passed(
    doc: str, element_id: str, from_stage: str
) -> None:
    text = _element(doc, element_id)
    assert _WIRE_KEY in text
    assert f'`from_stage` is `"{from_stage}"`' in text


@pytest.mark.parametrize(("doc", "element_id", "from_stage"), _SITES)
def test_stage_doc_reports_the_recorded_fields(
    doc: str, element_id: str, from_stage: str
) -> None:
    text = _element(doc, element_id)
    for field in ("recipe", "released_at", "predicate_snapshot"):
        assert field in GateRelease.model_fields
        assert f"`{field}`" in text, (doc, field)


@pytest.mark.parametrize(("doc", "element_id", "from_stage"), _SITES)
def test_release_rule_sits_outside_every_rendered_range(
    doc: str, element_id: str, from_stage: str
) -> None:
    """Text inside an el-begin/el-end range is rendered into the codex prompt."""
    before, tag, _ = _cmd(doc, raw=True).partition(f"<!-- el: {element_id} -->")
    assert tag, f"{doc} has no element {element_id}"
    begins = re.findall(r"<!-- el-begin: (\S+) -->", before)
    ends = re.findall(r"<!-- el-end: (\S+) -->", before)
    assert sorted(begins) == sorted(ends)


def test_impl_release_comment_is_conditional_marked_and_never_fatal() -> None:
    text = _element("auto-dev-impl.md", "impl.gate-release-mention")
    assert "`queue_metadata.regressed_into_stage` is null" in text
    assert "cw post-comment" in text
    assert "`posted_comment_ids`" in text
    assert "never changes the status" in text
