"""Tests for ``cw.stage_preamble`` (#4598): the comment rule reaches every stage.

The other rules are pinned in ``test_opencode_runner.py``, where they shipped.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from cw.gh import AGENT_COMMENT_MARKER
from cw.opencode_runner import build_stage_prompt
from cw.stage_preamble import COMMENT_PROVENANCE_RULE


@pytest.mark.parametrize(
    ("stage", "clean_review"),
    [
        ("plan", False),
        ("impl", False),
        ("review", False),
        ("review", True),
        ("finalize", False),
    ],
    ids=["plan", "impl", "review", "clean-review", "finalize"],
)
def test_every_opencode_stage_prompt_carries_comment_rule(
    stage: str, clean_review: bool
) -> None:
    prompt = build_stage_prompt(
        stage, "T-1", Path("/wt"), session_id="abc123", clean_review=clean_review
    )
    assert prompt.count(COMMENT_PROVENANCE_RULE) == 1


@pytest.mark.parametrize(
    ("stage", "clean_review"),
    [("plan", False), ("impl", False), ("review", False), ("review", True)],
    ids=["plan", "impl", "review", "clean-review"],
)
def test_every_sentinel_template_names_both_fields(
    stage: str, clean_review: bool
) -> None:
    prompt = build_stage_prompt(
        stage, "T-1", Path("/wt"), session_id="abc123", clean_review=clean_review
    )
    assert '"posted_comment_ids": []' in prompt
    assert '"post_failure_reason": null' in prompt


def test_the_rule_names_the_marker_cw_reads() -> None:
    assert AGENT_COMMENT_MARKER in COMMENT_PROVENANCE_RULE
