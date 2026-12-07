"""Doc pin for the regress-that-ends-with-no-code-change report (#4052).

The section is report-only: it names how an IMPL run that a regress sent back
records that it changed no code, and it changes no gate.
"""

from __future__ import annotations

from tests._shared.workflow_text import _bash_fences, _cmd, _norm

_HEADING = "### Regress that ends with no code change (#4052)"
_REVIEW_TAG = "<!-- el: impl.regress-review-findings -->"
_NEXT_TAG = "<!-- el-begin: impl.dispatch-detection -->"
_FENCE = r"""
# MODE=arrival: first action of the stage, before the branch-freshness merge.
# MODE=completion: after the final commit and push; only this mode prints a verdict.
MODE=arrival
SID=$(jq -r '.session_id // empty' .claude/cw-context.json)
OLD=$(cut -d' ' -f1 .cw/arrival-head 2>/dev/null)
if [ "$MODE" = arrival ]; then
  if [ -n "$SID" ] && [ "$OLD" != "$SID" ]; then
    printf '%s %s\n' "$SID" "$(git rev-parse HEAD)" > .cw/arrival-head
  fi
elif [ -n "$SID" ] && [ "$OLD" = "$SID" ]; then
  ARRIVAL=$(cut -d' ' -f2 .cw/arrival-head)
  # Exit 0 means the tree is unchanged since arrival. A marker-only commit
  # counts as no code change.
  git diff --quiet "$ARRIVAL" HEAD && echo "no code change" || echo "code changed"
else
  echo "regress_no_code_change: unknown (arrival head not recorded)"
fi""".removeprefix("\n")


def _raw_content() -> str:
    return _cmd("auto-dev-impl.md", raw=True)


def _raw_section() -> str:
    content = _raw_content()
    start = content.index(_HEADING)
    return content[start : content.index(_NEXT_TAG, start)]


def _section() -> str:
    return _norm(_raw_section())


def _prose() -> str:
    """The section without its fence, so a fence comment cannot satisfy a pin."""
    return _norm(_raw_section().replace(_FENCE, ""))


def test_section_sits_inside_the_regress_review_findings_element() -> None:
    content = _raw_content()

    assert content.count(_HEADING) == 1
    assert content.index(_REVIEW_TAG) < content.index(_HEADING)
    assert content.index(_HEADING) < content.index(_NEXT_TAG)


def test_section_adds_no_element_tag() -> None:
    section = _raw_section()

    assert "<!-- el" not in section


def test_section_names_the_regress_key_and_the_arrival_file() -> None:
    section = _section()

    assert "queue_metadata.regressed_into_stage" in section
    assert ".cw/arrival-head" in section
    assert "<session_id> <sha>" in section
    assert "git rev-parse HEAD" in section
    assert "before the branch-freshness merge" in section


def test_section_names_the_comparison_and_the_marker_rule() -> None:
    section = _section()

    assert "git diff --quiet" in section
    assert "marker-only" in section
    assert "counts as no code change" in _prose()


def test_section_names_the_friction_line_and_its_unknown_form() -> None:
    section = _section()

    assert "regress_no_code_change: <reason>" in section
    assert "regress_no_code_change: unknown (arrival head not recorded)" in section
    assert "friction_highlights" in section
    assert "report only" in section


def test_prose_orders_the_two_runs_of_the_fence() -> None:
    prose = _prose()

    assert "MODE=arrival" in prose
    assert "right after the operator-directions command" in prose
    assert "its first field differs from the current" in prose
    assert "MODE=completion" in prose
    assert "after the final commit and push" in prose
    assert "Only this run prints a verdict" in prose
    assert "With no arrival record, or one recorded by another" in prose


def test_prose_says_what_to_record_for_each_verdict() -> None:
    prose = _prose()

    assert "completion run printed `no code change`" in prose
    assert "write no such line" in prose
    assert "copy that line into" in prose


def test_section_names_the_reason_vocabulary() -> None:
    section = _section()

    for reason in (
        "already_satisfied",
        "not_binding",
        "conflicts_with_plan",
        "nothing_delivered",
    ):
        assert reason in section


def test_section_refuses_agent_authored_comments_as_direction() -> None:
    section = _section()

    assert "agent-authored" in section
    assert "carries no authority" in section
    assert "cw review constrain" in section


def test_section_holds_exactly_the_one_required_fence() -> None:
    assert _bash_fences(_raw_section()) == [_FENCE]
