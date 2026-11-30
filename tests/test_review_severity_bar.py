"""Doc and prompt pins for the review severity bar (#3996, RFC 0017 D-6/D-7/D-9).

The canonical bar lives in ``cw.models.review_severity_bar``. Markdown carries
a byte-identical copy; these tests pin every copy so a drift fails CI.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from cw.codex_review import _REVIEWER_ROLE_AGENT_FILES, _build_reviewer_prompt
from cw.models.review_severity_bar import (
    REVIEW_SEVERITY_BAR,
    REVIEW_TRIGGER_IN_CONSEQUENCE,
)
from cw.review_findings import CapturedDiff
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
    assert "review engine" not in bar.lower()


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


@pytest.mark.parametrize("capable", [True, False])
@pytest.mark.parametrize("role", sorted(_REVIEWER_ROLE_AGENT_FILES))
def test_every_reviewer_prompt_carries_both_constants(
    *, role: str, capable: bool
) -> None:
    prompt = _build_reviewer_prompt(
        role,
        agent_spec_text="SPEC",
        diff=CapturedDiff(text="diff --git a/x.py b/x.py\n"),
        changed_files=["x.py"],
        plan_text=None,
        ticket_text=None,
        project_rubrics=None,
        repo_policy_section=None,
        sensitive_hits=[],
        capable=capable,
    )
    assert REVIEW_SEVERITY_BAR in prompt
    assert REVIEW_TRIGGER_IN_CONSEQUENCE in prompt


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


def _passage(start: str, end: str) -> str:
    """One Checkpoint 3a passage of ``auto-dev-review.md``, whitespace-normalized."""
    return _norm(_section_between(_cmd("auto-dev-review.md"), start, end))


def test_4c_should_fix_bar() -> None:
    section = _passage(
        "- **(4c) SHOULD_FIX bar (#3996).**", "- **(4d) Plan-scope precedence"
    )
    for needle in (
        "**DEFER** only a concrete wrong behavior with its trigger that you "
        "judge non-blocking",
        "Everything below the bar is **REJECT**",
        "with a one-line `rationale` and files nothing",
        "Repo review engine findings are outside this bar: never `reject` one, "
        "and `defer` stays allowed whatever its scenario.",
        "An operator-settled outcome (accept, reject or defer, from the "
        "operator send-back cross-check) wins over this bar.",
        "(4f) is the one named exception",
    ):
        assert needle in section, needle


def test_4d_follows_the_bar() -> None:
    section = _passage(
        "- **(4d) Plan-scope precedence", "- **(4c) Operator send-back cross-check"
    )
    for needle in (
        "A SHOULD_FIX below the (4c) SHOULD_FIX bar is REJECT instead",
        "one that stays DEFER also states the trigger or the requirement in its "
        "rationale",
        "MUST_FIX and engine findings keep DEFER.",
    ):
        assert needle in section, needle


def test_no_diff_anchor_follows_the_bar() -> None:
    section = _passage("4. **OPERATOR ACTIONABLE (#1817).**", "**Invariant:**")
    for needle in (
        "routes through ordinary DEFER (bucket 3) when it meets the (4c) "
        "SHOULD_FIX bar",
        "its rationale stating the trigger or the requirement",
        "and REJECT otherwise",
        "engine findings are never rejected",
    ):
        assert needle in section, needle


def test_bucket_three_keeps_engine_and_operator_routing() -> None:
    section = _passage("3. **DEFER.**", "4. **OPERATOR ACTIONABLE")
    assert "Repo review engine findings route as they do today" in section
    assert "an operator-dictated `defer` stands" in section
    assert "MUST_FIX deferral rules are unchanged." in section


def test_action_list_keeps_engine_and_operator_routing() -> None:
    section = _passage("The **action list** (bucket 1)", "**Adjudication is judgment**")
    assert "engine findings route as they do today" in section
    assert "an operator-dictated `defer` stands" in section


def test_forced_deferral_rationale_states_the_trigger() -> None:
    section = _passage(
        "- **Deferrals (bucket 3):**", "- **Operator actions (bucket 4):**"
    )
    assert (
        "A forced SHOULD_FIX deferral ((4d), `no_diff_anchor`) must do the same, "
        "because the rendered entry carries no consequence field."
    ) in section


def test_later_defer_statements_cite_the_bar() -> None:
    assert "Non-blocking SHOULD_FIX findings follow the (4c) SHOULD_FIX bar" in _norm(
        _cmd("auto-dev-review.md")
    )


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
    (kitchen_sink,) = [
        line for line in sysadmin.splitlines() if line.startswith("- **Kitchen-sink**")
    ]
    assert "MUST_FIX" in kitchen_sink
    assert "otherwise a NIT" in kitchen_sink
    assert "unless it causes a concrete wrong behavior" in kitchen_sink
    pm = _read(".claude/agents/product-manager-reviewer.md")
    assert "**NIT (unjustified scope creep):**" in pm
