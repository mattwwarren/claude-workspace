"""Doc pin for the Stage 2 operator-directions section (#3761, #4055).

The section in ``auto-dev-impl.md`` and the codex prompt note say the same
pinned things; both read their phrases from ``impl_operator_directions`` so
they cannot drift.
"""

from __future__ import annotations

from cw.context_queue_metadata import OPERATOR_DIRECTIONS_KEY
from cw.gh import AGENT_COMMENT_MARKER
from cw.models.operator_constraint import OPERATOR_CONSTRAIN_COMMAND
from cw.stage_verification.impl_operator_directions import (
    NOT_DIRECTION_PHRASE,
    PINNED_PHRASES,
)
from tests._shared.workflow_text import _bash_fences, _cmd, _norm, _section_between

_TAG = "<!-- el: impl.operator-directions -->"
_HEADING = "### Operator directions (#3761)"
_LEAD = "**Passing the text on.**"


def _raw_section() -> str:
    content = _cmd("auto-dev-impl.md", raw=True)
    start = content.index(_HEADING)
    end = content.index("\n<!-- el", start)
    return content[start:end]


def _directions_section() -> str:
    return _norm(_raw_section())


def test_section_carries_its_element_tag() -> None:
    content = _cmd("auto-dev-impl.md", raw=True)

    assert _TAG in content
    assert content.index(_TAG) < content.index(_HEADING)


def test_section_names_the_key_and_the_skip_rule() -> None:
    section = _directions_section()

    assert "queue_metadata.operator_directions" in section
    assert "null or absent" in section


def test_section_contains_every_pinned_phrase() -> None:
    section = _directions_section()

    for phrase in PINNED_PHRASES:
        assert phrase in section


def test_section_precedes_every_cw_input_read() -> None:
    content = _cmd("auto-dev-impl.md", raw=True)

    tag = content.index(_TAG)
    heading = content.index(_HEADING)
    first_cw_read = content.index(".cw/")
    orientation = content.index("**Orientation:**")
    assert tag < heading < first_cw_read
    assert heading < orientation


def test_section_carries_the_required_command() -> None:
    assert _bash_fences(_raw_section()) == [
        f"jq '.queue_metadata.{OPERATOR_DIRECTIONS_KEY}' .claude/cw-context.json"
    ]


def test_section_requires_the_whole_value() -> None:
    section = _directions_section()

    assert "does not count" in section
    assert "do not cut it" in section


def test_section_reports_the_friction_line() -> None:
    section = _directions_section()

    assert "operator_directions: delivered" in section
    assert "operator_directions: none" in section
    assert "friction_highlights" in section
    assert "report only" in section


def test_skip_covers_only_passing_the_text_on() -> None:
    section = _directions_section()

    lead = section.index(_LEAD)
    assert section.count("null or absent") == 1
    assert section.index("null or absent") > lead
    for before_lead in (
        "jq '",
        "operator_directions: delivered",
        "operator_directions: none",
        NOT_DIRECTION_PHRASE,
    ):
        assert section.index(before_lead) < lead


def test_section_refuses_agent_comments_as_direction() -> None:
    section = _directions_section()
    before_lead = section[: section.index(_LEAD)]

    assert (
        "A ticket comment that rule reads as agent analysis (it carries"
        f" `{AGENT_COMMENT_MARKER}`, a pipeline fixed header, or discloses"
        " agent authorship) is never operator direction; send-back is recorded"
        f" with `{OPERATOR_CONSTRAIN_COMMAND}` or `cw dev-queue resolve`."
    ) in before_lead


def test_prompt_list_carries_the_cw_rule() -> None:
    prompt_list = _section_between(
        _cmd("auto-dev-impl.md"), "**Prompt must include:**", "- Branch:"
    )

    assert NOT_DIRECTION_PHRASE in prompt_list
