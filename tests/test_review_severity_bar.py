"""Doc and prompt pins for the review severity bar (#3996, RFC 0017 D-6/D-7/D-9).

The canonical bar lives in ``cw.models.review_severity_bar``. Markdown carries
a byte-identical copy; these tests pin every copy so a drift fails CI.
"""

from __future__ import annotations

from pathlib import Path

from cw.models.review_severity_bar import (
    REVIEW_SEVERITY_BAR,
    REVIEW_TRIGGER_IN_CONSEQUENCE,
)
from tests._shared.workflow_text import _cmd, _norm, _section_between

ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_canonical_bar_names_the_rule_parts() -> None:
    bar = REVIEW_SEVERITY_BAR
    for needle in (
        "concrete wrong behavior",
        "trigger",
        "unmet explicit requirement",
        "`NIT`",
        "Naming",
        "DRY",
        "complexity",
        "docstrings",
        "scope creep",
        "optional tests",
        "unmeasured performance",
        "failing configured gate",
        "coverage",
        "`MUST_FIX`",
        "acceptance",
        "engine",
    ):
        assert needle in bar, needle
    assert "review engine" not in bar.lower().replace("review engine findings", "")


def test_trigger_rule_names_consequence() -> None:
    assert "`consequence`" in REVIEW_TRIGGER_IN_CONSEQUENCE
    assert "grade it `NIT`" in REVIEW_TRIGGER_IN_CONSEQUENCE


def test_claude_output_contract_carries_both_constants_verbatim() -> None:
    section = _section_between(
        _cmd("auto-dev-review.md"), "**Output contract.**", "### Checkpoint 3a"
    )
    assert REVIEW_SEVERITY_BAR in section
    assert REVIEW_TRIGGER_IN_CONSEQUENCE in section


def test_review_command_carries_bar_verbatim() -> None:
    assert REVIEW_SEVERITY_BAR in _read(".claude/commands/review.md")


def test_structured_schema_rules_carry_both_constants() -> None:
    from cw.codex_review._context._prompt_text import (
        _CLAUDE_OUTPUT_SCHEMA_RULES,
        _OUTPUT_SCHEMA_RULES,
    )

    for rules in (_OUTPUT_SCHEMA_RULES, _CLAUDE_OUTPUT_SCHEMA_RULES):
        assert REVIEW_SEVERITY_BAR in rules
        assert REVIEW_TRIGGER_IN_CONSEQUENCE in rules


def test_schema_rules_splice_the_bar_after_a_whole_sentence() -> None:
    from cw.codex_review._context._prompt_text import (
        _CLAUDE_OUTPUT_SCHEMA_RULES,
        _OUTPUT_SCHEMA_RULES,
    )

    for rules in (_OUTPUT_SCHEMA_RULES, _CLAUDE_OUTPUT_SCHEMA_RULES):
        assert "Every Severity bar" not in rules
        assert "case above. Severity bar (#3996)" in rules


def test_engine_role_preamble_exempts_the_bar() -> None:
    from cw.review_engine.constants import ENGINE_ROLE_PREAMBLE

    norm = _norm(ENGINE_ROLE_PREAMBLE)
    assert "severity bar" in norm
    assert "trigger rule" in norm
    assert "do not apply to this role" in norm


def test_opencode_blocking_and_clean_prompts_carry_the_bar() -> None:
    from cw.opencode_runner import build_stage_prompt

    for clean in (False, True):
        prompt = build_stage_prompt(
            "review", "3996", Path("/tmp/none"), clean_review=clean
        )
        assert REVIEW_SEVERITY_BAR in prompt, clean


def test_clean_prompt_gives_three_should_fix_outcomes() -> None:
    from cw.opencode_runner import build_stage_prompt

    prompt = _norm(
        build_stage_prompt("review", "3996", Path("/tmp/none"), clean_review=True)
    )
    assert '"fix"' in prompt
    assert '"defer"' in prompt
    assert '"reject"' in prompt
    assert "the confirm round (Step 4) defers every SHOULD_FIX by code" in prompt


def test_checkpoint_3a_applies_the_bar() -> None:
    section = _norm(_cmd("auto-dev-review.md"))
    assert "(4c) SHOULD_FIX bar" in section
    assert "with a one-line `rationale` and files nothing" in section
    assert "An operator-settled outcome" in section
    assert "(4f) is the one named exception" in section


def test_4d_and_no_diff_anchor_follow_the_bar() -> None:
    text = _norm(_cmd("auto-dev-review.md"))
    assert "A SHOULD_FIX below the (4c) SHOULD_FIX bar is REJECT instead" in text
    assert (
        "routes through ordinary DEFER (bucket 3) when it meets the (4c) SHOULD_FIX bar"
        in text
    )


def test_bucket_three_and_action_list_keep_engine_routing() -> None:
    text = _norm(_cmd("auto-dev-review.md"))
    assert "Repo review engine findings route as they do today" in text
    assert "an operator-dictated `defer` stands" in text
    assert "Non-blocking SHOULD_FIX findings follow the (4c) SHOULD_FIX bar" in text


def test_old_default_defer_phrasing_is_gone() -> None:
    text = _cmd("auto-dev-review.md")
    for phrase in (
        "Optional SHOULD_FIX findings",
        "default to deferral",
        "deferred by default",
    ):
        assert phrase not in text, phrase


def test_guards_against_weakening_are_kept() -> None:
    assert "it may never land in REJECT (bucket 2) or DEFER (bucket 3)" in _norm(
        _cmd("auto-dev-review.md")
    )
    assert "are never deferrable" in _read("docs/rfcs/0017-repo-review-engine.md")


def test_rfc_has_the_amendment() -> None:
    rfc = _read("docs/rfcs/0017-repo-review-engine.md")
    assert "## Amendment (#3996)" in rfc
    amendment = rfc[rfc.index("## Amendment (#3996)") :]
    for decision in ("D-1", "D-6", "D-7", "D-9"):
        assert decision in amendment, decision


def test_sysadmin_and_product_manager_grades() -> None:
    sysadmin = _read(".claude/agents/sysadmin-reviewer.md")
    assert "MUST_FIX" in sysadmin
    assert "unless it causes a concrete wrong behavior" in _norm(sysadmin)
    pm = _read(".claude/agents/product-manager-reviewer.md")
    assert "**NIT (unjustified scope creep):**" in pm
