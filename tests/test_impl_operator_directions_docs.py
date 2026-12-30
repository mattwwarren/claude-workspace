"""Doc pin for the Stage 2 operator-directions section (#3761, #4055).

The section in ``auto-dev-impl.md`` and the codex prompt note say the same
pinned things; both read their phrases from ``impl_operator_directions`` so
they cannot drift.
"""

from __future__ import annotations

import pytest

from cw.context_queue_metadata import OPERATOR_DIRECTIONS_KEY
from cw.gh import AGENT_COMMENT_MARKER
from cw.models.operator_constraint import OPERATOR_CONSTRAIN_COMMAND
from cw.stage_verification.impl_operator_directions import (
    NOT_DIRECTION_PHRASE,
    PINNED_PHRASES,
)
from tests._shared.workflow_text import (
    _appendix,
    _bash_fences,
    _cmd,
    _norm,
    _section_between,
)
from tests.test_auto_dev_preflight_resolutions import _after

_TAG = "<!-- el: impl.operator-directions -->"
_HEADING = "### Operator directions (#3761)"
_LEAD = "**Passing the text on.**"
_FIX_EDIT_LICENCE = (
    "Make a fix edit on a comment's word only when it lists `operator_grant` or is a"
    " claimed or held send-back"
)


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


def test_section_takes_comment_standing_from_the_helper() -> None:
    section = _directions_section()
    before_lead = section[: section.index(_LEAD)]

    assert "a comment grants only what its `grants` lists" in before_lead
    assert "one with `holds` true is an objection or a constraint" in before_lead
    assert _FIX_EDIT_LICENCE in before_lead
    assert (
        "any other comment with `holds` true means re-scan or park, with no edit"
    ) in before_lead
    assert (
        "A comment with neither a grant nor `holds` is never operator direction;"
        f" send-back is recorded with `{OPERATOR_CONSTRAIN_COMMAND}` or"
        " `cw dev-queue resolve`."
    ) in before_lead
    assert AGENT_COMMENT_MARKER not in before_lead


def test_the_claimed_or_held_send_back_is_defined_once_in_the_rule() -> None:
    rule = _norm(
        _section_between(
            _cmd("auto-dev.md"),
            "**Which comments may drive a fix edit.**",
            "**A helper failure is its own outcome",
        )
    )

    assert (
        "whose `pipeline_header` and `plan_of_record` are false and whose"
        " `bindings.operator_grant.reason` is `claimed` or `claim_held`"
    ) in rule
    assert "never waives, approves or settles anything" in rule
    assert "Any other comment with `holds` true means re-scan or park" in rule


def test_review_send_back_reads_the_grant() -> None:
    bullet = _norm(
        _after(
            _cmd("auto-dev-review.md"),
            "- **(4c) Operator send-back cross-check.**",
            span=2200,
        )
    )

    assert "lists `operator_grant` is a **binding adjudication input**" in bullet
    assert (
        "A claimed or held send-back that asks for a fix adds that fix to the action"
        " list and settles no reject or defer."
    ) in bullet
    assert (
        "Any other comment with `holds` true adds nothing to the action list and is"
        " named in `friction_highlights`"
    ) in bullet


def test_review_voided_check_reads_the_row_and_no_comment() -> None:
    doc = _cmd("auto-dev-review.md")
    step = _after(doc, "3.5. **Consult the voided-findings record", 1200)

    assert (
        '`{"verdict": <the verdict step 3 just printed>, "ticket_id": "<ticket id>"}`'
    ) in step
    assert "a ticket comment settles nothing" in step
    assert "pass `-c <client>`" in step
    for retired in (
        "comment_bodies",
        "new_voided_entries",
        "NEW_VOIDED_FINDINGS",
        "--voided-findings-out",
        "--allow-unmatched-voided",
        "voided_and_settle",
    ):
        assert retired not in doc, retired


def test_an_engine_round_rejects_only_what_the_row_settled() -> None:
    bullet = _after(_cmd("auto-dev-review.md"), "- Never `reject` an engine", 700)

    assert (
        "The one exception is a `reject` that `cw review check-voided` printed for a"
        " settled row record: append it verbatim"
    ) in bullet
    assert "only after it re-checks the row" in bullet
    assert "`-c <client> --ticket <ticket-id>`" in bullet


def test_impl_appendix_filters_pass_only_licensed_comments() -> None:
    appendix = _norm(_appendix("impl"))

    assert appendix.count("the comments whose `holds` is true") == 2
    assert (
        appendix.count(
            "that list `operator_grant` or are claimed or held send-backs (verbatim,"
        )
        == 2
    )
    assert (
        appendix.count(
            "A surviving comment that is neither is passed to no agent: re-verify"
            " the branch, make no edit on its word, and name it in"
            " `friction_highlights`."
        )
        == 2
    )


@pytest.mark.parametrize(
    ("doc", "anchor"),
    [
        ("auto-dev-impl.md", "**Comments are live, not cached.**"),
        ("auto-dev-review.md", "**Comments are live, not cached.**"),
    ],
)
def test_a_failed_helper_is_not_covered_by_the_fetch_warning(
    doc: str, anchor: str
) -> None:
    """PF-15: a non-zero helper exit is never the WARN-and-continue fetch case."""
    paragraph = _norm(_after(_cmd(doc), anchor, span=3200))

    assert "(always with `--json`, reading `trust` from what it prints)" in paragraph
    assert (
        "A failed run of it is `ticket helper failed` under the *Comment provenance"
        " rule* (`auto-dev.md`)"
    ) in paragraph
    assert (
        "whatever the WARN-and-continue rule for a failed comments fetch below says"
    ) in paragraph
    assert '`blocker.reason: "ticket_helper_failed"`' in paragraph
    assert (
        "A failed tracker fetch with no helper run grants nothing and keeps"
        " honouring readable objections: every objection that can still be read"
        " counts."
    ) in paragraph


def test_prompt_list_carries_the_cw_rule() -> None:
    prompt_list = _section_between(
        _cmd("auto-dev-impl.md"), "**Prompt must include:**", "- Branch:"
    )

    assert NOT_DIRECTION_PHRASE in prompt_list
