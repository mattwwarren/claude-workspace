"""Guard tests: the repo review engine prose agrees with the code (RFC 0017, #3039).

Pure-markdown assertions in the style of ``test_agent_comment_provenance.py``
and ``test_review_convergence_docs.py``. The engine round itself is tested in
Python (``tests/test_review_engine_*.py``); this file pins only what the
prose promises the CLI, so a later edit cannot reorder a step, drop a
fail-closed exit mapping, let the prose drift from ``ENGINE_PREAMBLE``, or
re-introduce a ``reject`` path for an engine finding.

The load-bearing contracts:

- Step 3a.5 is the one separately headed engine branch, and it sequences
  ``converge config``, ``preflight``, ``workspace init``, ``materialize``, an
  inline Read of ``SKILL.md``, ``record``, ``workspace reconcile`` and
  Checkpoint 3a in that order, with no shell-side finding logic;
- the preamble in the prose is byte-equal to ``ENGINE_PREAMBLE``;
- an engine finding is never rejected;
- ``review_engine_modified`` is registered and documented in lockstep;
- the ``operator-settle --outcome defer`` sequence is documented three times.
"""

from __future__ import annotations

import re
from pathlib import Path

from cw.auto_dev_result import KNOWN_BLOCKER_REASONS
from cw.review_engine.constants import (
    ENGINE_AGGREGATOR_PREAMBLE,
    ENGINE_PREAMBLE,
    ENGINE_ROLE,
    ENGINE_ROLE_PREAMBLE,
    FRICTION,
    EngineRoundFailure,
)
from cw.review_engine_manifest_io import EngineManifestRejection
from tests._shared.workflow_text import _appendix, _cmd, changelog_entry
from tests.test_agent_comment_provenance import _blocker_reason_table, _table_reasons
from tests.test_auto_dev_preflight_resolutions import _after

ROOT = Path(__file__).resolve().parent.parent

REVIEW = "auto-dev-review.md"
REASON = "review_engine_modified"
STEP_HEADING = "### Step 3a.5: Engine round"
CHECKPOINT_HEADING = "### Checkpoint 3a"
ERROR_RULE_ANCHOR = "**The `converge config` error rule (#2787).**"
CLEAN_RE_REVIEW_ANCHOR = "**Clean mode (#2787): the sparse-feedback skip never fires.**"
DEFER_SEQUENCE_DOCS = (
    ".claude/commands/auto-dev-review.md",
    "docs/dispatch-runbook.md",
    ".claude/skills/cw-orchestration/SKILL.md",
)
DEFER_COMMAND = "cw review converge operator-settle"
DEFER_FLAG = "--outcome defer"


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _step_section() -> str:
    content = _cmd(REVIEW)
    start = content.index(STEP_HEADING)
    end = content.index(CHECKPOINT_HEADING, start)
    return content[start:end]


def _error_rule_paragraph() -> str:
    content = _cmd(REVIEW)
    start = content.index(ERROR_RULE_ANCHOR)
    return content[start : content.index("\n\n", start)]


def _clean_re_review_paragraph() -> str:
    content = _cmd(REVIEW)
    start = content.index(CLEAN_RE_REVIEW_ANCHOR)
    return content[start : content.index("\n\n", start)]


def _engine_round_paragraph() -> str:
    content = _cmd(REVIEW)
    start = content.index("**Engine round (RFC 0017, #3039).**")
    return content[start : content.index("**Close the reviewer round", start)]


# --- Step 3a.5 ------------------------------------------------------------------


def test_engine_branch_heading_appears_exactly_once() -> None:
    content = _cmd(REVIEW)
    assert content.count(STEP_HEADING) == 1
    assert content.count("### Step 3a.5") == 1
    assert content.index(STEP_HEADING) < content.index(CHECKPOINT_HEADING)


def test_step_calls_each_command_in_order() -> None:
    section = _step_section()
    anchors = (
        "cw review engine preflight",
        "cw review workspace init",
        "cw review engine materialize",
        "Read `<skill_dir>/SKILL.md`",
        "cw review engine record",
        "cw review workspace reconcile",
        "Checkpoint 3a",
        "cw review consolidate",
        "cw review check-voided",
        "cw review converge suppress",
        "cw review adjudicate",
        "cw review converge record-round",
    )
    positions = [section.index(anchor) for anchor in anchors]
    assert positions == sorted(positions), anchors


def test_converge_config_precedes_the_step_in_the_engine_pointer() -> None:
    content = _cmd(REVIEW)
    pointer = _after(content, "**Engine branch (RFC 0017, #3039).**", span=900)
    assert "cw review converge config" in pointer
    assert "Step 3a.5" in pointer
    assert 'skip "Reviewer-set selection" through the "Output contract"' in pointer
    assert content.index("**Clean-mode head (#2787).**") < content.index(
        "**Engine branch (RFC 0017, #3039).**"
    )


def test_step_has_no_shell_side_finding_logic() -> None:
    section = _step_section()
    assert "jq" not in section
    assert "--jq" not in section
    assert "```" not in section


def test_step_maps_exit_codes_to_blockers() -> None:
    section = _step_section()
    preflight = _after(section, "1. **Preflight.**", span=1400)
    assert "Exit 3" in preflight
    assert f'`blocker.reason: "{REASON}"`' in preflight
    assert "`touched`" in preflight
    assert "cw signal-park" in preflight
    assert "appendix" in preflight
    for lead in ("3. **Materialize the skill.**", "5. **Record the round.**"):
        window = _after(section, lead, span=1500)
        assert "Exit 3" in window, lead
        assert '`blocker.reason: "agent_block"`' in window, lead
        assert "`retry_eligible: true`" in window, lead
        assert "Any other non-zero exit is `agent_block`" in window, lead
    assert "`retry_eligible: false`" in section


def test_step_records_the_engine_role_as_the_whole_roster() -> None:
    section = _step_section()
    assert f'--role "{ENGINE_ROLE}"' in section
    assert f'["{ENGINE_ROLE}"]' in section


def test_step_forbids_the_skill_tool_and_reads_skill_md_inline() -> None:
    section = _step_section()
    window = _after(section, "4. **Run the engine inline.**", span=1600)
    assert "Do not call the Skill tool for the engine" in window
    assert "Read `<skill_dir>/SKILL.md`" in window
    assert "`skill_dir` field" in window
    assert "`args_line`" in window
    assert "do not rebuild or edit it" in window


def test_step_quotes_the_engine_preamble_verbatim() -> None:
    assert ENGINE_PREAMBLE in _step_section()
    assert ENGINE_PREAMBLE in _cmd(REVIEW)


def test_args_line_format_is_documented_in_the_contract_doc() -> None:
    contract = _read("docs/headless-contract.md")
    assert "cw-engine: schema_version=<n> head_sha=<40-hex HEAD>" in contract
    assert "summary_path=<absolute path> base_dir=<absolute skill_dir>" in contract


# --- never reject an engine finding ---------------------------------------------


def test_prose_forbids_rejecting_an_engine_finding() -> None:
    paragraph = _engine_round_paragraph()
    assert "Never `reject` an engine finding" in paragraph
    assert 'outcome: "operator_action"' in paragraph
    assert "believe is a false positive" in paragraph
    assert "`non_deferrable: true`" in paragraph
    assert "fingerprint" in paragraph


def test_prose_corrects_engine_route_refusals_and_never_coerces() -> None:
    paragraph = _engine_round_paragraph()
    assert "`engine_route: <code>: <file>: <fingerprint>`" in paragraph
    assert "exits 1" in paragraph
    assert "Never coerce the row" in paragraph


def test_no_engine_prose_names_a_reject_outcome_for_an_engine_finding() -> None:
    texts = [
        _step_section(),
        _engine_round_paragraph(),
        _read("docs/dispatch-runbook.md").split(
            "**Deferring an engine MUST_FIX (RFC 0017, #3039).**", 1
        )[1][:1800],
    ]
    for text in texts:
        for match in re.finditer(r"reject", text):
            context = text[max(0, match.start() - 40) : match.end() + 60].lower()
            assert any(
                negation in context
                for negation in ("never", "refused", "forbidden", "not ")
            ), context
        assert 'outcome: "reject"' not in text


# --- the converge config error rule and the clean-mode re-review ----------------


def test_error_rule_carries_the_engine_clause() -> None:
    paragraph = _error_rule_paragraph()
    assert "**Engine clause (RFC 0017, #3039).**" in paragraph
    assert "non-null `engine`" in paragraph
    assert "`engine_error`" in paragraph
    assert "never fall back to the built-in reviewer roster" in paragraph
    assert "`engine_unresolvable: <engine_error>`" in paragraph
    assert "Step 3a.5" in paragraph


def test_error_rule_is_still_stated_once() -> None:
    assert _cmd(REVIEW).count(ERROR_RULE_ANCHOR) == 1


def test_clean_re_review_points_back_to_the_engine_step() -> None:
    paragraph = _clean_re_review_paragraph()
    assert "Step 3a.5" in paragraph
    assert f'`["{ENGINE_ROLE}"]` only' in paragraph


# --- the operator-settle defer sequence -----------------------------------------


def test_defer_sequence_is_documented_in_three_places() -> None:
    for rel in DEFER_SEQUENCE_DOCS:
        text = _read(rel)
        window = _after(text, "Deferring an engine MUST_FIX", span=3200)
        assert DEFER_COMMAND in window, rel
        assert DEFER_FLAG in window, rel
        assert "`fingerprint`" in window, rel
        assert "DEFERRED" in window, rel
        assert "engine::<fingerprint>" in window, rel
        assert "cw dev-queue requeue <T> -c <C>" in window, rel
        assert "cw review converge status" in window, rel
        assert "`coverage.*`" in window, rel


def test_defer_sequence_has_five_steps_in_the_runbook() -> None:
    text = _read("docs/dispatch-runbook.md")
    start = text.index("**Deferring an engine MUST_FIX (RFC 0017, #3039).**")
    section = text[start : text.index("A `coverage.*` or `acceptance.*`", start)]
    steps = re.findall(r"^(\d)\. ", section, flags=re.MULTILINE)
    assert steps == ["1", "2", "3", "4", "5"]


def test_defer_sequence_has_five_numbered_steps_in_the_command_file() -> None:
    window = _after(_cmd(REVIEW), "An engine MUST_FIX the operator accepts", span=1700)
    assert re.findall(r"\((\d)\) ", window) == ["1", "2", "3", "4", "5"]


# --- blocker reason lockstep ----------------------------------------------------


def test_review_engine_modified_is_a_known_blocker_reason() -> None:
    assert REASON in KNOWN_BLOCKER_REASONS


def test_review_engine_modified_is_a_row_of_the_auto_dev_blocker_table() -> None:
    assert REASON in _table_reasons(_blocker_reason_table())


def test_review_engine_modified_is_in_the_stage_three_exit_table() -> None:
    content = _cmd("auto-dev.md")
    row = next(
        line
        for line in content.splitlines()
        if line.startswith("| S3 `cw review engine preflight` exits 3")
    )
    assert f'`blocker.reason: "{REASON}"`' in row
    assert "BLOCKED_ON_USER" in row


def test_review_engine_modified_is_in_the_headless_contract_row() -> None:
    contract = _read("docs/headless-contract.md")
    row = next(
        line for line in contract.splitlines() if line.startswith(f"| `{REASON}` |")
    )
    assert "cw review engine allow" in row
    assert "`retry_eligible: false`" in row


def test_appendix_names_the_park_as_a_fourth_blocking_findings_trigger() -> None:
    appendix = _appendix("review")
    start = appendix.index("## Blocking-findings comment rule")
    end = appendix.index("\n## ", start + 1)
    section = appendix[start:end]
    assert "**Fourth trigger (RFC 0017, #3039)" in section
    assert f'`blocker.reason: "{REASON}"`' in section
    assert "same fixed header" in section
    assert "`touched`" in section
    assert appendix.count("## Blocking-findings comment rule") == 1


# --- contract, events and config docs -------------------------------------------


def test_headless_contract_documents_the_engine_skill_contract() -> None:
    contract = _read("docs/headless-contract.md")
    start = contract.index("### 12.10 Engine-Skill Contract")
    section = contract[start:]
    assert "ENGINE_PREAMBLE" in section
    assert ENGINE_PREAMBLE in " ".join(section.replace('"', "").split())
    assert ".cw/review-engine/<round-id>/summary.json" in section
    assert "never the Skill tool" in section
    for command in ("preflight", "materialize", "record", "allow"):
        assert f"| `{command} " in section, command
    assert "Exit 3" in section or "| Exit 3 |" in section
    assert "files outside the skill directory" in " ".join(section.split()).lower() or (
        "outside" in section and "`guarded_paths`" in section
    )
    assert "### 12.13 Known Limitation: Unguarded Files" in section
    assert "Files the engine reads or runs that sit outside" in " ".join(
        section.split()
    )


def test_headless_contract_lists_every_round_failure_with_its_friction() -> None:
    contract = _read("docs/headless-contract.md")
    start = contract.index("### 12.12 Engine Round Failures")
    section = contract[start : contract.index("### 12.13", start)]
    for failure in EngineRoundFailure:
        assert f"| `{failure}` |" in section, failure
        assert FRICTION[failure].split(":")[0] in section, failure


def test_headless_contract_no_longer_says_s1_only() -> None:
    contract = _read("docs/headless-contract.md")
    assert "S1 only" not in contract
    assert "`engine_non_deferrable`" in contract
    assert "`engine_coverage_incomplete`" in contract


def test_events_doc_documents_review_engine_allowed() -> None:
    events = _read("docs/events.md")
    start = events.index("### `review.engine_allowed`")
    section = events[start : events.index("\n### ", start + 1)]
    for key in ("ticket_id", "client", "head_sha", "reason", "actor", "recorded_at"):
        assert f'"{key}"' in section, key
    assert "cw review engine allow" in section
    assert "Event first, then save" in section
    assert "Deliberately **not** added to `_DEFAULT_OPERATOR_EVENT_TYPES`" in section


def test_events_doc_documents_the_deferred_outcome_and_engine_key() -> None:
    events = _read("docs/events.md")
    start = events.index("### `review.finding_settled`")
    section = events[start : events.index("\n### ", start + 1)]
    assert '`outcome` is `"DEFERRED"`' in section
    assert "`key` is `engine::<fingerprint>`" in section
    assert "--outcome defer" in section


def test_config_reference_documents_the_engine_context_and_doctor_warning() -> None:
    config = _read("config/CONFIG_REFERENCE.md")
    start = config.index("### Review Engine")
    section = config[start : config.index("\n## ", start + 1)]
    assert "`review.engine`" in section
    assert "`{skill, guarded_paths}`" in section
    assert "(schema 19)" in section
    assert "`review-engine/<client>/<lane>`" in section
    assert "default branch" in section
    assert "not guarded" in section
    assert "stale context below schema 19" in section
    assert "`review_engine_modified`" in section


def test_changelog_carries_the_engine_bullet_with_operator_note() -> None:
    # Why: search the whole file, not just [Unreleased]. The bullet moves to a
    # version section at release, and a section-bounded slice fails every cut.
    bullet = changelog_entry("(RFC 0017, #3039)")
    assert bullet.startswith("- **")
    assert "**Operator note:**" in bullet
    for needle in (
        REASON,
        "cw review engine allow",
        "--outcome defer",
        "dev-queue schema is now 55",
        "schema is now 19",
        "review-engine/<client>/<lane>",
    ):
        assert needle in bullet, needle


# --- RFC 0018 A4 (#3216): the codex engine lane ------------------------------

_UNSUPPORTED = "review_engine_unsupported_backend"


def _flat(text: str) -> str:
    return " ".join(text.replace('"', "").split())


def _contract_section(heading: str, end: str) -> str:
    contract = _read("docs/headless-contract.md")
    start = contract.index(heading)
    return contract[start : contract.index(end, start + 1)]


def test_headless_contract_pins_the_codex_preambles_verbatim() -> None:
    section = _flat(_contract_section("### 12.10 Engine-Skill Contract", "### 12.11"))
    assert _flat(ENGINE_ROLE_PREAMBLE) in section
    assert _flat(ENGINE_AGGREGATOR_PREAMBLE) in section
    assert "ENGINE_ROLE_PREAMBLE" in section
    assert "ENGINE_AGGREGATOR_PREAMBLE" in section
    assert "codex configuration" in section
    assert "reviewer_sandbox_mode" not in section


def test_headless_contract_documents_the_manifest() -> None:
    section = _contract_section("### 12.14 Codex Engine Manifest", "\n## 13.")
    for needle in (
        "`cw-engine.json`",
        "`manifest_version`",
        "`backends`",
        "`roles`",
        "`aggregation_prompt`",
        "cw schema show review-engine-manifest",
        "`codex_not_declared`",
        "`manifest_invalid`",
        "`no_codex_manifest`",
    ):
        assert needle in section, needle
    for reason in EngineManifestRejection:
        assert f"`{reason}`" in section, reason


def test_headless_contract_versions_the_manifest_separately() -> None:
    section = _contract_section("### 12.9 Version History", "### 12.10")
    assert "| `manifest_version` | Changes |" in section
    assert "| 1 | Initial manifest. Tracked in #3216. |" in section


def test_validate_section_documents_the_kind_option() -> None:
    section = _contract_section("### 12.8 `cw review engine validate", "### 12.9")
    assert "`--kind {summary,manifest}`" in section
    assert (
        "review engine manifest valid: manifest_version=1 backends=codex roles=<n>"
        in section
    )


def test_headless_contract_has_the_unsupported_backend_row() -> None:
    section = _contract_section("### 4.2 `blocker.reason`", "\n### 4.3")
    row = next(
        line
        for line in section.splitlines()
        if line.startswith(f"| `{_UNSUPPORTED}` |")
    )
    for cause in (
        "backend_unsupported",
        "no_codex_manifest",
        "codex_not_declared",
        "manifest_invalid",
    ):
        assert f"`{cause}`" in row, cause
    assert "`retry_eligible: false`" in row


def test_engine_docs_drop_the_claude_native_only_claim() -> None:
    config = _read("config/CONFIG_REFERENCE.md")
    assert "Claude-native review lanes only" not in config
    assert "review.confirm_backend: none" in config
    assert _UNSUPPORTED in config
    runbook = _read("docs/dispatch-runbook.md")
    assert f"**Park: `{_UNSUPPORTED}` (#3216).**" in runbook
    assert "`review.confirm_backend: none`" in runbook


def test_events_doc_names_the_codex_confirm_emitter() -> None:
    events = _read("docs/events.md")
    start = events.index("### `review.confirm_escalated`")
    section = events[start : events.index("\n### ", start + 1)]
    assert "cw.codex_engine_confirm.engine_confirm_park" in section
    assert "codex_review_signal_failed" in section


def test_changelog_carries_the_codex_engine_migration_line() -> None:
    bullet = changelog_entry("(RFC 0018 A4, #3216)")
    assert "**Operator note:**" in bullet
    assert "cause=no_codex_manifest" in bullet
    assert _UNSUPPORTED in bullet


def test_command_doc_carries_only_the_park_release_tag() -> None:
    doc = _read(".claude/commands/auto-dev-review.md")
    lines = doc.splitlines()
    index = lines.index("<!-- el: review.engine-park-release -->")
    assert lines[index + 1].startswith("**Releasing a `review_engine_modified` park.**")


# --- #3885: the codex completion check's operator-ruled prose ------------------

_RULING = "authorized by operator ruling on #3885"
_ADR_0014 = "docs/adr/0014-timers-never-destroy-work.md"
_ADR_CLARIFICATION = (
    "## Clarification (#3885): the review-engine completion check's "
    "bounded process group"
)


def _adr_clarification() -> str:
    adr = _read(_ADR_0014)
    start = adr.index(_ADR_CLARIFICATION)
    return adr[start : adr.index("\n## ", start + 1)]


def test_adr_0014_records_the_completion_check_clarification() -> None:
    assert _read(_ADR_0014).count(_ADR_CLARIFICATION) == 1
    section = _flat(_adr_clarification())
    assert _RULING in section
    assert "does not claim the ADR text above" in section
    for label in ("(a)", "(b)", "(c)", "(d)"):
        assert f"**{label}**" in section, label


def test_round_failures_section_cites_the_ruling_and_the_adr() -> None:
    section = _flat(_contract_section("### 12.12 Engine Round Failures", "### 12.13"))
    assert _RULING in section
    assert "released by an operator requeue and is not auto-retried" in section, (
        "a host-load checker timeout must be an operator requeue, not a retry"
    )
    assert "summary=stale-round" in section, "round-id mismatch token undocumented"
    assert (
        "is reported as `engine_head_mismatch`, and one whose status is `incomplete`"
        " or that omits a manifest role as `engine_coverage_incomplete`"
    ) in section, "completion-check head/coverage members undocumented"
    assert "ADR-0014" in section
    assert "Clarification (#3885)" in section


def test_trust_boundary_paragraph_states_no_sandbox_and_the_residual_risk() -> None:
    section = _flat(_contract_section("### 12.13 Known Limitation", "### 12.14"))
    assert "**Completion checker trust boundary (#3885).**" in section
    assert "There is no OS sandbox" in section
    assert "engine_precheck" in section
    assert "file-borne credentials and network access are reachable" in section
    assert (
        "a transitive import outside the skill directory and `guarded_paths` "
        "is not covered by the engine-change guard"
    ) in section


def test_trust_boundary_records_the_accepted_residual_risk() -> None:
    section = _flat(_contract_section("### 12.13 Known Limitation", "### 12.14"))
    for needle in (
        "**Accepted residual risk (#3888).**",
        "Operator decision, 2026-11-29",
        "build no hardening (no per-client allowlist, no OS sandbox, no check of "
        "`.cw/` after the run)",
        "again after a checker that exits 0 within its timeout",
        "the checker can mutate git-excluded `.cw/` state, which `engine_precheck` "
        "does not see",
        "it can write anything that user can write",
        "limits environment variables only, not what it can read",
        "A descendant that calls `setsid` survives the process-group kill",
        "Every angle needs code merged to the default branch first, which has "
        "already passed CI and review",
        "cw does not verify it",
        "runs the ticket branch's copy, which need not be merged",
        "nothing parks one outside both",
        "never fetches",
        "cw has a single operator",
        "it is not specific to the checker",
        "Reopen #3888 or file a successor if any of these becomes true: the "
        "engine's trust root changes (the checker stops running from "
        "default-branch git bytes), cw gains a second operator, a "
        "`completion_check` runs against a repository whose merges are not gated "
        "by CI and review, or an incident shows a checker writing outside its "
        "checkout.",
    ):
        assert needle in section, needle


def test_manifest_section_documents_the_completion_check_key() -> None:
    section = _flat(_contract_section("### 12.14 Codex Engine Manifest", "\n## 13."))
    assert "**`completion_check` (#3885).**" in section
    for needle in (
        "`{path, timeout_seconds}`",
        "an integer from 1 to 900, default 300",
        "a regular file and not a symlink",
        "after the role turns and before the aggregation turn",
        "no shell",
        "the fresh directory the skill was extracted into",
        "distinct from `TMPDIR` itself",
        "the worktree is never the cwd",
        "an environment of `PATH` and `LANG` (each only when set) plus `TMPDIR`",
        "A background helper must redirect its output, otherwise the run is "
        "reported as `checker_timeout`",
        "rejected as `schema_invalid` by a cw that predates #3885 (fail-closed)",
    ):
        assert needle in section, needle


def test_runbook_documents_the_completion_check_failure() -> None:
    runbook = _flat(_read("docs/dispatch-runbook.md"))
    start = runbook.index("**Codex completion check: `engine_completion_check_failed`")
    paragraph = runbook[start : runbook.index("**Park:", start)]
    assert "engine_completion_check_failed: <reason>" in paragraph
    assert "`agent_block`" in paragraph
    assert "not retry-eligible" in paragraph
    assert "released by an operator requeue, not auto-retried" in paragraph
    assert "retry-eligible `engine_head_mismatch` and `engine_coverage_incomplete`" in (
        paragraph
    )
    # Every reason is non-retryable; the retry-eligible cases are other members.
    # The old wording inverted this ("Only these ... reasons are not
    # retry-eligible" followed by the retry-eligible cases).
    assert "Only these `engine_completion_check_failed` reasons" not in paragraph
