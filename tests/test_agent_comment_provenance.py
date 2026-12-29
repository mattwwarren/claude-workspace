"""Guard tests: agent-comment provenance + the destructive-directive gate (#2097).

Pure-markdown assertions over the auto-dev pipeline instruction files, plus the
one code-side coupling the prose depends on (``KNOWN_BLOCKER_REASONS``).
Mirrors the ``read_text()`` + literal-substring/window convention of
``test_plan_persistence.py``: ``_cmd``/``_appendix`` come from
``tests.conftest`` (#1787), ``_after``/``_nearby`` from
``test_auto_dev_preflight_resolutions`` rather than being duplicated.

Background: an automated session posts tracker comments under the operator's
own account, so an agent-written comment and one the operator typed are
byte-indistinguishable. A pipeline-authored comment directing a destructive
cleanup was read by a later Stage-3 session as binding operator instruction,
and that session exited ``blocked`` on an invented ``blocker.reason`` that
exists nowhere in cw but read like a documented routing code. The fix has three
halves: a machine-readable marker every producer appends, one shared trust rule
the reader sites reference instead of restating, and a warn-only registry so an
unrecognised reason is visibly unrecognised.
"""

import re
from pathlib import Path

from cw.auto_dev_result import (
    DESTRUCTIVE_DIRECTIVE_BLOCKER_REASON,
    KNOWN_BLOCKER_REASONS,
)
from cw.gh import AGENT_COMMENT_MARKER, is_agent_authored
from cw.ticket_snapshot import BindReason, Purpose
from tests._shared.workflow_text import _appendix, _cmd, _norm
from tests.test_auto_dev_preflight_resolutions import _after, _nearby

RULE_ANCHOR = "## Comment provenance rule (#2097)"
# The cross-reference every reader site carries. Deliberately the phrase, not
# the whole sentence: the four sites word the surrounding clause differently,
# but all name the same section so the rule stays single-sourced.
RULE_REFERENCE = "*Comment provenance rule* in `.claude/commands/auto-dev.md`"
PIPELINE_HEADERS = (
    "## Pending Verification Scan",
    "## Multi-Marker Gate Blocked",
    "## Blocking Review Findings",
    "## Operator-Actionable Review Findings",
)
PREFLIGHT_MARKER = "<!-- auto-dev-preflight-resolutions -->"
HELPER_FAILED_REASON = "ticket_helper_failed"
DEFINITIONS_ANCHOR = "## 14. Comment provenance and the ticket helper trust report"
CONTRACT_DOC = Path(__file__).resolve().parent.parent / "docs" / "headless-contract.md"


def _rule_section() -> str:
    content = _cmd("auto-dev.md")
    start = content.index(RULE_ANCHOR)
    end = content.index("## Tool-Use Denial Exit", start)
    return content[start:end]


def _definitions_section() -> str:
    """Contract section 14: what the ticket helper applies and prints (#4599)."""
    content = CONTRACT_DOC.read_text(encoding="utf-8")
    return content[content.index(DEFINITIONS_ANCHOR) :]


def _blocker_reason_table() -> str:
    """Return the `blocker.reason` Values table body from auto-dev.md."""
    content = _cmd("auto-dev.md")
    start = content.index("### `blocker.reason` Values")
    end = content.index("### Field Notes", start)
    return content[start:end]


def _status_enum_table() -> str:
    """Return the Status Enum (closed) table body from auto-dev.md (#2442).

    Bounded by the next heading, the `blocker.reason` Values table -- which
    ``_blocker_reason_table`` parses and this table never reaches.
    """
    content = _cmd("auto-dev.md")
    start = content.index("### Status Enum (closed)")
    end = content.index("### `blocker.reason` Values", start)
    return content[start:end]


def _table_reasons(table: str) -> list[str]:
    """Return the first-column code span of every data row in *table*."""
    reasons: list[str] = []
    for line in table.splitlines():
        if not line.startswith("| `"):
            continue
        match = re.match(r"\|\s*`([^`]+)`\s*\|", line)
        if match is not None:
            reasons.append(match.group(1))
    return reasons


# --------------------------------------------------------------------------
# The shared rule itself
# --------------------------------------------------------------------------


def test_rule_section_exists_and_names_the_marker() -> None:
    """The contract carries one named section defining the marker (#2097)."""
    section = _definitions_section()
    assert AGENT_COMMENT_MARKER in section
    assert "never an operator decision" in section


def test_rule_lists_every_pipeline_fixed_header() -> None:
    """All four fixed headers + the plan-of-record post are named in one place."""
    section = _definitions_section()
    for header in PIPELINE_HEADERS:
        assert header in section, header
    assert "plan-of-record post" in section


def test_rule_denies_the_three_authority_uses() -> None:
    """An agent-authored comment is not approval, settlement, or adjudication."""
    section = _definitions_section()
    assert "plan-approval evidence" in section
    assert "settlement answer" in section
    assert "adjudication" in section


def test_rule_preserves_the_two_operator_authority_channels() -> None:
    """Only an unmarked human comment or a pre-flight resolutions comment binds."""
    section = _definitions_section()
    assert "unmarked comment written by a human" in section
    assert PREFLIGHT_MARKER in section
    assert "deliberately binding" in section


def test_rule_requires_producers_to_append_the_marker() -> None:
    """The producer half of the rule is stated as a hard requirement."""
    window = _after(_rule_section(), "**Producers MUST mark.**", span=700)
    assert AGENT_COMMENT_MARKER in window
    assert "Linear" in window
    assert "on its own line after a blank line" in window


def test_rule_exempts_plan_of_record_from_the_step1a_header_set() -> None:
    """The #1650 existing-plan exclusion stays keyed on the four headers only."""
    window = _after(
        _definitions_section(), "**Scope note — the plan-of-record post.**", 700
    )
    assert "existing-plan extraction" in window
    assert "plan-of-record excluded" in window


def test_rule_takes_grants_and_holds_from_the_helper() -> None:
    section = _norm(_rule_section())
    assert "`cw ticket snapshot <ticket> -c <client> --json`" in section
    assert "passing `--posted-id <id>` for every comment this session posted" in section
    assert "A comment grants only what its `grants` lists" in section
    for purpose in (
        "operator_grant",
        "approval_token",
        "voided_and_settle",
        "approved_plan",
    ):
        assert f"`{purpose}`" in section, purpose
    assert (
        "count every comment whose `holds` is true, and also every comment whose"
        " `pipeline_header` is true"
    ) in section
    assert "`recorded: false` is not a failure" in section
    assert "docs/headless-contract.md" in section


def test_rule_requires_the_node_id_for_a_posted_comment() -> None:
    """A URL passed as an id holds every grant on the ticket (#4599)."""
    section = _norm(_rule_section())
    assert "that id is the comment's **node id**, not its URL" in section
    assert "match it to the comment's `id` in the fresh fetch" in section
    assert "`node_id`" in section
    assert "a URL passed as an id holds every comment grant" in section


def test_rule_leaves_the_definitions_to_the_contract() -> None:
    section = _rule_section()
    assert "Closed phrase set:" not in section
    assert "self-discloses" not in section


def test_rule_makes_a_helper_failure_its_own_outcome() -> None:
    section = _norm(_rule_section())
    window = section[section.index("**A helper failure is its own outcome") :]
    assert "`ticket helper failed`" in window
    assert "exits non-zero" in window
    assert "whatever a WARN-and-continue rule for a failed comments fetch says" in (
        window
    )
    assert "Grant nothing from any comment" in window
    assert "keep honouring every objection you can read" in window
    assert f'`blocker.reason: "{HELPER_FAILED_REASON}"`' in window
    assert "`plan_pending_approval` or `review_pending_approval`" in window
    for command in ("resolve", "approve", "requeue"):
        assert f"cw dev-queue {command} <ticket> -c <client>" in window, command
    assert "Fix the helper error first" in window
    assert window.count("does not get past a failing helper") == 2
    assert "When the tracker fetch itself failed and the helper was not run" in window


def test_definitions_document_the_unrecorded_fields() -> None:
    section = _norm(_definitions_section())
    assert (
        "`row_found`: true when a queue row was read for the ticket, false when"
        " there is none, null when the queue could not be read"
    ) in section
    assert (
        "When `recorded` is false, `previous_digest` is the digest the row holds now,"
        " or null when it has none or could not be read, and `comments` is the number"
        " of comments in this run's document."
    ) in section


def test_definitions_name_every_bind_reason_and_purpose() -> None:
    section = _definitions_section()
    for value in (*BindReason, *Purpose):
        assert f"`{value.value}`" in section, value


def test_definitions_state_who_may_write_the_resolutions() -> None:
    section = _norm(_definitions_section())
    for needle in (
        "`preflight_resolutions`",
        "`OWNER`, `MEMBER` or `COLLABORATOR`",
        "`trust.body_resolutions_bind`",
        "`trust.body_resolutions_reason`",
        "a declared non-GitHub tracker",
        "`operator_ids` is not used",
        "A hardening edit made after a row answer is not a new delta",
        "reaches a fresh row there only once a snapshot exists",
        "`cw review constrain`",
        "retried once",
    ):
        assert needle in section, needle


def test_definitions_name_the_cap_and_the_upgrade_order() -> None:
    section = _norm(_definitions_section())
    assert "Install this version of cw before its command docs" in section
    assert "A ticket over a snapshot cap" in section
    assert "do not get past a failing helper" in section


# --------------------------------------------------------------------------
# Destructive-directive gate
# --------------------------------------------------------------------------


def test_rule_gates_every_destructive_directive_class() -> None:
    """All four destructive act classes are enumerated in the gate."""
    window = _after(_rule_section(), "### Destructive-directive gate", span=1600)
    assert "delete a remote branch" in window
    assert "force-push" in window
    assert "discard uncommitted or committed work" in window
    assert "close or reopen a ticket" in window
    assert "marked or not" in window


def test_rule_gate_exit_shape_is_pinned() -> None:
    """The gate's exit names the registered reason, details, and retry policy."""
    window = _after(_rule_section(), "### Destructive-directive gate", span=1600)
    assert DESTRUCTIVE_DIRECTIVE_BLOCKER_REASON in window
    assert "`retry_eligible: false`" in window
    assert "quoting the" in window


def test_rule_forbids_inventing_a_blocker_reason() -> None:
    """The `x_` freeform namespace is the documented alternative to inventing."""
    window = _after(_rule_section(), "**Never invent a `blocker.reason`.**", span=800)
    assert "`x_`" in window
    assert "unrecognized" in window


# --------------------------------------------------------------------------
# Reader sites cross-reference the rule (ii)
# --------------------------------------------------------------------------


def test_plan_step1a_existing_plan_exclusion_names_the_headers_inline() -> None:
    """codex renders this range and cannot run the helper, so the four headers
    are listed here rather than behind a pointer (#4599)."""
    window = _nearby(
        _cmd("auto-dev-plan.md"), "MUST NOT be treated as an existing plan", span=500
    )
    for header in PIPELINE_HEADERS:
        assert f"`{header}`" in window, header
    assert "the plan-of-record post is deliberately NOT one" in window


def test_plan_step1a_decision_excludes_every_agent_authored_comment() -> None:
    """The 'later non-pipeline comment' branch defers to the shared rule."""
    content = _cmd("auto-dev-plan.md")
    window = _after(
        content,
        "**Plan found (sufficient) + a later non-pipeline comment present**",
        span=500,
    )
    assert RULE_REFERENCE in window
    assert "marks agent-authored" in window


def test_checkpoint1_resumed_draft_approval_requires_operator_authority() -> None:
    """The Large-scope resumed-draft carve-out cannot be cleared by an agent."""
    content = _cmd("auto-dev-plan.md")
    window = _after(content, "**Comment path:**", span=400)
    assert RULE_REFERENCE in window
    assert "never approval evidence" in window


def test_step1c0_settlement_comment_must_carry_operator_authority() -> None:
    """Step 1c.0's ordinary ticket comments are provenance-gated."""
    window = _after(
        _appendix("plan"),
        "Locate **all** ordinary ticket comments posted after that park comment",
        span=800,
    )
    assert RULE_REFERENCE in window
    assert "lists `operator_grant` in `grants`" in window
    assert "no other comment can supply this decision" in window


def test_review_4c_send_back_is_provenance_gated() -> None:
    """4c's binding adjudication input excludes agent-authored comments."""
    window = _after(
        _cmd("auto-dev-review.md"),
        "- **(4c) Operator send-back cross-check.**",
        span=1200,
    )
    assert RULE_REFERENCE in window
    assert "binding adjudication input" in window


def test_review_4c_carries_the_destructive_directive_gate() -> None:
    """A destructive directive in a send-back comment exits blocked, not acts."""
    window = _after(
        _cmd("auto-dev-review.md"),
        "- **(4c) Operator send-back cross-check.**",
        span=1200,
    )
    assert DESTRUCTIVE_DIRECTIVE_BLOCKER_REASON in window
    assert "delete a remote branch" in window


def test_finalize_semantic_resolve_cross_references_the_gate() -> None:
    """auto-dev-finalize.md's fail-closed model names the destructive gate."""
    window = _after(
        _cmd("auto-dev-finalize.md"),
        "The decision is made by a deterministic script, never by agent judgement",
        span=1000,
    )
    assert RULE_REFERENCE in window
    assert DESTRUCTIVE_DIRECTIVE_BLOCKER_REASON in window


# --------------------------------------------------------------------------
# Producer sites append the marker (i)
# --------------------------------------------------------------------------


def test_plan_of_record_post_appends_the_marker() -> None:
    window = _after(
        _cmd("auto-dev-plan.md"),
        "**THEN** post the same plan as a comment on the ticket",
        span=800,
    )
    assert AGENT_COMMENT_MARKER in window


def test_plan_blocking_findings_comment_appends_the_marker() -> None:
    window = _after(
        _cmd("auto-dev-plan.md"),
        "**Blocking-findings comment rule (#1815).**",
        span=1600,
    )
    assert AGENT_COMMENT_MARKER in window


def test_consolidated_park_comment_appends_the_marker() -> None:
    window = _after(
        _appendix("plan"),
        "`### Draft plan (unreviewed — context only)` with the full draft text.",
        span=600,
    )
    assert AGENT_COMMENT_MARKER in window


def test_review_blocking_findings_summary_appends_the_marker() -> None:
    window = _after(
        _cmd("auto-dev-review.md"),
        "**Blocking-findings comment rule (#1815, third trigger #1817).**",
        span=1600,
    )
    assert AGENT_COMMENT_MARKER in window


def test_review_appendix_blocking_findings_appends_the_marker() -> None:
    window = _after(
        _appendix("review"),
        "**Blocking-findings comment rule (#1815).**",
        span=1600,
    )
    assert AGENT_COMMENT_MARKER in window


def test_operator_actionable_findings_comment_appends_the_marker() -> None:
    window = _after(
        _appendix("review"),
        "**Operator-actionable findings comment rule (#1817).**",
        span=1600,
    )
    assert AGENT_COMMENT_MARKER in window


def test_finalize_pr_link_comment_appends_the_marker() -> None:
    """The PR-link comment (#2097: previously unmarked and header-less)."""
    window = _after(
        _cmd("auto-dev-finalize.md"),
        "4. **Post to Linear:** Comment on the ticket (the `tickets` role's "
        "create-comment operation) with the PR link",
        span=700,
    )
    assert AGENT_COMMENT_MARKER in window


def test_finalize_findings_comment_appends_the_marker() -> None:
    """The finalize review-findings comment (#2794) is agent analysis too."""
    window = _after(
        _appendix("finalize"),
        "**Provenance marker (#2097):** the marker is appended here",
        span=500,
    )
    assert AGENT_COMMENT_MARKER in window
    assert RULE_REFERENCE in window


# --------------------------------------------------------------------------
# Routed producer sites post through the seam (#2810)
# --------------------------------------------------------------------------

SEAM_COMMAND = "cw post-comment"


def test_rule_says_seam_posts_already_carry_the_marker() -> None:
    window = _after(_rule_section(), "**Producers MUST mark.**", span=900)
    assert SEAM_COMMAND in window


def test_plan_blocking_findings_comment_names_the_seam() -> None:
    window = _after(
        _cmd("auto-dev-plan.md"),
        "**Blocking-findings comment rule (#1815).**",
        span=1600,
    )
    assert SEAM_COMMAND in window


def test_review_blocking_findings_summary_names_the_seam() -> None:
    window = _after(
        _cmd("auto-dev-review.md"),
        "**Blocking-findings comment rule (#1815, third trigger #1817).**",
        span=1600,
    )
    assert SEAM_COMMAND in window


def test_review_appendix_blocking_findings_names_the_seam() -> None:
    window = _after(
        _appendix("review"),
        "**Blocking-findings comment rule (#1815).**",
        span=1600,
    )
    assert SEAM_COMMAND in window


def test_operator_actionable_findings_comment_names_the_seam() -> None:
    window = _after(
        _appendix("review"),
        "**Operator-actionable findings comment rule (#1817).**",
        span=1600,
    )
    assert SEAM_COMMAND in window


def test_finalize_findings_comment_names_the_seam() -> None:
    window = _after(
        _appendix("finalize"),
        "**Provenance marker (#2097):** the marker is appended here",
        span=500,
    )
    assert SEAM_COMMAND in window


# --------------------------------------------------------------------------
# Registry <-> prose conformance
# --------------------------------------------------------------------------


def test_new_reason_row_exists_in_the_auto_dev_table() -> None:
    assert DESTRUCTIVE_DIRECTIVE_BLOCKER_REASON in _table_reasons(
        _blocker_reason_table()
    )


def test_helper_failed_reason_is_documented_and_registered() -> None:
    assert HELPER_FAILED_REASON in _table_reasons(_blocker_reason_table())
    assert HELPER_FAILED_REASON in KNOWN_BLOCKER_REASONS


def test_new_reason_is_registered() -> None:
    assert DESTRUCTIVE_DIRECTIVE_BLOCKER_REASON in KNOWN_BLOCKER_REASONS


def test_every_documented_reason_is_registered() -> None:
    """The auto-dev.md table and KNOWN_BLOCKER_REASONS cannot drift (#2097).

    Parses the table's first-column code spans rather than restating them, so
    a row added to the prose without a registry entry fails here instead of
    surfacing to an operator as ``?reason`` / ``(unrecognized)``.
    """
    documented = _table_reasons(_blocker_reason_table())
    assert documented, "blocker.reason table parsed as empty — anchor drifted"
    assert set(documented) <= KNOWN_BLOCKER_REASONS


def test_tracker_mcp_gate_status_row_exists_in_the_auto_dev_table() -> None:
    """The #2442 Status Enum row is pinned here, not by the sweep above.

    ``test_every_documented_reason_is_registered`` walks only the
    `blocker.reason` Values table, so a Status Enum row has no automatic
    drift protection without this dedicated check.
    """
    table = _status_enum_table()
    assert "tracker_mcp_unavailable" in _table_reasons(table)
    assert "#2442" in table


# --------------------------------------------------------------------------
# #2617: self-disclosure fallback, drift-guarded against the code predicate
# --------------------------------------------------------------------------


def test_rule_has_self_disclosure_clause() -> None:
    """#2617: the rule carries the self-disclosure clause and names the code mirror
    before the phrase-list anchor, so the drift span below never contains it."""
    section = _definitions_section()
    assert "when any of these holds" in section
    assert "when either holds" not in section
    assert "self-discloses non-operator authorship" in section
    assert "Fail closed" in section
    mirror = section.index("cw.gh.is_agent_authored")
    assert mirror < section.index("Closed phrase set:")


def test_rule_phrase_examples_match_the_code_predicate() -> None:
    """#2617 drift guard: every backticked phrase the rule lists must be matched by
    the code predicate. The span is bounded by the anchors, so an empty
    extraction cannot pass."""
    section = _definitions_section()
    start = section.index("Closed phrase set:")
    end = section.index("Fail closed", start)
    phrases = re.findall(r"`([^`]+)`", section[start:end])
    assert len(phrases) >= 6
    for phrase in phrases:
        assert is_agent_authored(phrase), phrase


def test_rule_keeps_unmarked_human_authority_and_stays_fail_closed() -> None:
    """#2617: the unmarked-human channel survives, and the clause says the check
    never promotes a comment."""
    section = _definitions_section()
    assert "unmarked comment written by a human" in section
    assert "never promotes" in section
