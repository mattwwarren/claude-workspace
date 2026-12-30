"""Guard tests: persist plan drafts across blocked headless attempts (#1510).

Pure-markdown assertions over the auto-dev pipeline instruction files. Mirrors
the ``read_text()`` + literal-substring/window convention of
``test_auto_dev_preflight_resolutions.py`` / ``test_plan_format_only_findings.py``.
``_cmd`` is imported from ``tests.conftest`` (#1787); ``_after``/``_nearby``
are imported from ``test_auto_dev_preflight_resolutions`` rather than
duplicated, since that file already defines and exports them.

Background: when the headless Stage-1 plan pipeline exits `blocked` with
`plan_unreviewable` or `plan_unsound` after a Step 1f.3 MUST_FIX-persists-
after-1-cycle, the in-progress (not-yet-approved) plan text used to be
discarded entirely. This adds a new local persistence artifact,
`.cw/plan-draft.md`, written on those three headless blocked exits, so a
subsequent retry attempt can resume from it (Step 1a) instead of
regenerating the plan from scratch. `.cw/plan.md` itself (the Stage-2
implementation contract) is never touched by this change — it remains
written only by Step 1g.

#1649 extends persistence to EVERY Stage-1 human-gated headless exit with a
plan in hand — the Step 4c `ambiguities_pending_resolution` /
`premises_pending_verification` exits (including the combined exit) and
Checkpoint 1's headless `plan_pending_approval` exit — via a shared
draft-persistence rule in Step 1c's headless branch that each exit clause
references.
"""

from tests._shared.workflow_text import _checkpoint1_section, _cmd
from tests.test_auto_dev_preflight_resolutions import _after, _nearby

DRAFT_FILE = ".cw/plan-draft.md"
PLAN_FILE = ".cw/plan.md"

BLOCKED_EXIT_ROW_ANCHOR = (
    "- `plan_review_deadlock`, `plan_review_unconverged`, `plan_unsound`, "
    "`plan_unreviewable` → EXIT `blocked`"
)
BLOCKED_EXIT_REASONS = (
    "plan_unreviewable",
    "plan_unsound",
    "plan_review_deadlock",
    "plan_review_unconverged",
)


def _step1a_section() -> str:
    content = _cmd("auto-dev-plan.md")
    start = content.index("### Step 1a: Check for Existing Plan")
    end = content.index("### Step 1b:")
    return content[start:end]


def _step1e_section() -> str:
    content = _cmd("auto-dev-plan.md")
    start = content.index("### Step 1e: Pre-flight Already-Satisfied Check")
    end = content.index("### Step 1f:")
    return content[start:end]


def _step1c_headless_section() -> str:
    content = _cmd("auto-dev-plan.md")
    start = content.index("4. **Headless mode:**")
    end = content.index("### Step 1d:")
    return content[start:end]


def _step1f3_section() -> str:
    content = _cmd("auto-dev-plan.md")
    start = content.index("**Step 1f.3 — Gating:**")
    end = content.index("**Codify lessons")
    return content[start:end]


def _step1g_section() -> str:
    content = _cmd("auto-dev-plan.md")
    start = content.index("### Step 1g: Persist Plan + Post to Linear")
    end = content.index("## Stage 1 Completion")
    return content[start:end]


# ---------------------------------------------------------------------------
# 1. Draft filename in all three Step 1f.3 headless blocked-exit clauses.
# ---------------------------------------------------------------------------


def test_step1f3_every_blocked_exit_writes_draft() -> None:
    """The headless blocked-exit row of the action table writes the draft file.

    RFC 0024 P8: one row covers every ledger-verdict ``blocked`` exit.
    """
    section = _step1f3_section()
    row = _after(section, BLOCKED_EXIT_ROW_ANCHOR, span=500)
    for reason in BLOCKED_EXIT_REASONS:
        assert f"`{reason}`" in section[section.index(BLOCKED_EXIT_ROW_ANCHOR) :][:200]
    assert DRAFT_FILE in row
    assert "write the plan's current text" in row


# ---------------------------------------------------------------------------
# 2. Draft filename in Step 1a's new read/resume instruction.
# ---------------------------------------------------------------------------


def test_step1a_resume_check_names_draft_file() -> None:
    """Step 1a's new resume-check bullet names the draft file and resumes."""
    section = _step1a_section()
    assert DRAFT_FILE in section
    assert "resuming, not regenerating" in section
    assert "skip Step 1b's generation entirely" in section


def test_step1a_resume_check_records_friction_highlights() -> None:
    """Resuming from a persisted draft is recorded in friction_highlights.

    `plan_source` stays the existing "generated" literal on a resume (no new
    enum value per the ticket's resolution), so friction_highlights is the
    only sentinel-visible signal that a plan was resumed rather than freshly
    generated.
    """
    section = _step1a_section()
    assert "friction_highlights" in section
    window = _after(section, "resuming, not regenerating", span=300)
    assert "friction_highlights" in window


# ---------------------------------------------------------------------------
# 3. Step 1a supersession-guard text: draft ignored whenever plan.md exists,
#    regardless of timestamps.
# ---------------------------------------------------------------------------


def test_step1a_supersession_guard_ignores_timestamps() -> None:
    """The ordering guard ignores the draft whenever plan.md exists, any timestamp."""
    section = _step1a_section()
    window = _after(section, "**Supersession/ordering guard:**", span=400)
    assert PLAN_FILE in window
    assert "already exists" in window
    assert f"ignore `{DRAFT_FILE}`" in window
    assert "regardless of either file's timestamp" in window


# ---------------------------------------------------------------------------
# 4. Checkpoint 1's widened auto-skip condition — one condition, two sources.
# ---------------------------------------------------------------------------


def test_checkpoint1_auto_skip_covers_both_sources_in_one_condition() -> None:
    """The headless auto-skip clause covers tracker-plan AND resumed-draft."""
    section = _checkpoint1_section()
    assert (
        f"if plan on the ticket or resumed from `{DRAFT_FILE}` → AUTO-SKIP "
        "plan-approval question"
    ) in section
    # Exactly one auto-skip clause — not a duplicated parallel branch.
    assert section.count("AUTO-SKIP plan-approval question") == 1


def test_a_large_plan_from_either_source_needs_row_approval() -> None:
    """#4646: finding a Large plan on the ticket approves nothing."""
    section = _checkpoint1_section()
    carve_out = _after(
        section,
        "**Large-scope carve-out on the ticket-plan and resumed-draft paths "
        "(#1650, #2102):**",
        span=4000,
    )
    assert "when the plan came from either source" in carve_out
    assert "`queue_metadata.plan_approved_at`" in carve_out
    assert "Without it, EXIT `plan_pending_approval`" in carve_out


def test_step1a_found_plan_is_extracted_and_never_pre_approved() -> None:
    """The Decision branch extracts a ticket plan without approving it."""
    section = _step1a_section()
    branch = section[section.index("**Plan found (sufficient):**") :]
    assert "never regenerate it" in branch
    assert "Finding a plan on the ticket approves nothing" in branch
    assert "pre-approved" not in branch


# ---------------------------------------------------------------------------
# 5. Step 1g's best-effort deletion instruction, after the plan.md write.
# ---------------------------------------------------------------------------


def test_step1g_deletes_draft_after_successful_write() -> None:
    """Step 1g best-effort deletes the draft after plan.md is written."""
    section = _step1g_section()
    write_idx = section.index("Verify the write (`test -s .cw/plan.md`)")
    delete_idx = section.index(f"delete `{DRAFT_FILE}`")
    assert write_idx < delete_idx

    window = _nearby(section, f"delete `{DRAFT_FILE}`", span=200)
    assert "best-effort" in window
    assert "must NOT fail Step 1g" in section


# ---------------------------------------------------------------------------
# 6. Step 1e's no_op exit best-effort deletion instruction.
# ---------------------------------------------------------------------------


def test_step1e_no_op_deletes_draft() -> None:
    """The no_op exit best-effort deletes the draft on the way out."""
    section = _step1e_section()
    assert f"if `{DRAFT_FILE}` is present, delete it" in section
    assert "best-effort" in section
    assert "must not fail this exit" in section


# ---------------------------------------------------------------------------
# 7. plan.md is still written only by Step 1g — unchanged Stage-2 contract.
# ---------------------------------------------------------------------------


def test_plan_md_still_written_only_by_step1g() -> None:
    """No step other than Step 1g is made to write .cw/plan.md."""
    content = _cmd("auto-dev-plan.md")
    assert content.count("Write the full reviewed plan text verbatim") == 1
    # The write instruction lives inside Step 1g's own section.
    assert "Write the full reviewed plan text verbatim" in _step1g_section()
    # Step 1a's resume check only ever reads/checks existence, never writes.
    step1a = _step1a_section()
    assert "Write the full reviewed plan text" not in step1a


# ---------------------------------------------------------------------------
# 8. Supersession scenario present: both files present → draft ignored,
#    approved plan wins.
# ---------------------------------------------------------------------------


def test_supersession_scenario_documented() -> None:
    """Both files present → draft is ignored, the approved plan.md wins."""
    section = _step1a_section()
    assert f"an approved `{PLAN_FILE}` always wins over a stale draft" in section


# ---------------------------------------------------------------------------
# 9. no_op-clears-draft scenario present: no_op exit + pre-existing draft
#    leaves no draft behind.
# ---------------------------------------------------------------------------


def test_no_op_clears_draft_scenario_documented() -> None:
    """A pre-existing draft must not survive a no_op exit."""
    section = _step1e_section()
    assert "must not survive a `no_op` exit" in section


# ---------------------------------------------------------------------------
# 10. #1649: the shared draft-persistence rule covers every Stage-1
#     human-gated headless exit, and each exit clause references it.
# ---------------------------------------------------------------------------


def test_step1c_declares_shared_draft_persistence_rule() -> None:
    """Step 1c's headless branch declares the shared draft-persistence rule."""
    section = _step1c_headless_section()
    window = _after(section, "**Draft-persistence rule", span=1200)
    assert DRAFT_FILE in window
    # The rule names all three human-gated park exits plus the existing
    # Step 1f.3 blocked-exit writes as instances of the same rule.
    assert "`ambiguities_pending_resolution`" in window
    assert "`premises_pending_verification`" in window
    assert "`plan_pending_approval`" in window
    assert "`plan_unreviewable`" in window
    assert "`plan_unsound`" in window


def test_step1c_draft_rule_captures_inserted_sections() -> None:
    """The rule persists the plan as it stands at exit, inserted sections included."""
    section = _step1c_headless_section()
    window = _after(section, "**Draft-persistence rule", span=1200)
    assert "as it stands at the moment of exit" in window
    assert "## Adopted Assumptions" in window
    assert "## Self-Verified Premises" in window


def test_step1c_ambiguities_exit_persists_draft() -> None:
    """The parked-non-empty ambiguities exit persists the draft before posting."""
    section = _step1c_headless_section()
    window = _after(
        section,
        "`parked` non-empty AND `unverified` empty → EXIT "
        "`ambiguities_pending_resolution`",
        span=300,
    )
    assert "draft-persistence rule" in window
    assert DRAFT_FILE in window


def test_step1c_premises_exit_persists_draft() -> None:
    """The unverified-premises exit persists the draft before posting."""
    section = _step1c_headless_section()
    window = _after(
        section,
        "`unverified` non-empty AND `parked` empty → EXIT "
        "`premises_pending_verification`",
        span=300,
    )
    assert "draft-persistence rule" in window


def test_step1c_combined_exit_persists_draft() -> None:
    """The combined premises+ambiguities exit persists the draft before posting."""
    section = _step1c_headless_section()
    window = _after(
        section,
        "`unverified` non-empty AND `parked` non-empty → EXIT "
        "`premises_pending_verification`",
        span=400,
    )
    assert "draft-persistence rule" in window


def test_checkpoint1_plan_pending_approval_persists_draft() -> None:
    """The headless large-scope plan_pending_approval exit persists the draft."""
    section = _checkpoint1_section()
    window = _after(
        section,
        "EXIT `plan_pending_approval` **through the Step 1c consolidated park**",
        span=700,
    )
    assert DRAFT_FILE in window
    assert "draft-persistence rule" in window


def test_park_exits_do_not_delete_draft() -> None:
    """The three park-exit clauses write the draft but never delete it."""
    section = _step1c_headless_section()
    for anchor in (
        "`parked` non-empty AND `unverified` empty → EXIT "
        "`ambiguities_pending_resolution`",
        "`unverified` non-empty AND `parked` empty → EXIT "
        "`premises_pending_verification`",
        "`unverified` non-empty AND `parked` non-empty → EXIT "
        "`premises_pending_verification`",
    ):
        assert "delete" not in _after(section, anchor, span=300).lower()


# ---------------------------------------------------------------------------
# 11. Blocked-exit clauses do NOT carry a deletion instruction (the
#     deliberate write-and-resume exception).
# ---------------------------------------------------------------------------


def test_blocked_exits_do_not_delete_draft() -> None:
    """The headless blocked-exit row writes the draft but never deletes it."""
    section = _step1f3_section()
    row = _after(section, BLOCKED_EXIT_ROW_ANCHOR, span=500)
    assert "delete" not in row.lower()


# ---------------------------------------------------------------------------
# 12. #1778: checkpoint writes during generation.
# ---------------------------------------------------------------------------

STEP1B_CHECKPOINT_HEADING = (
    "**Headless only — checkpoint the draft before review runs (#1778).**"
)
STEP1B_TELEMETRY_HEADING = (
    "**Headless only — after plan agent returns, emit `stage.entered`"
)
STEP1F4_CHECKPOINT_HEADING = "**Headless only — checkpoint the revised draft (#1778).**"
REVISION_PARAGRAPH = (
    'Re-spawn the **Plan** agent (`subagent_type: "Plan", model: "sonnet"`)'
)
EXHAUSTED_CYCLE_HEADING = "**Headless only — if the 1 revision cycle is exhausted"
CHECKPOINT_ORIGIN_HEADING = "**Checkpoint-origin note (#1778):**"


def _step1b_section() -> str:
    content = _cmd("auto-dev-plan.md")
    start = content.index("### Step 1b: Generate Plan")
    end = content.index("### Step 1c:")
    return content[start:end]


def _step1f4_section() -> str:
    content = _cmd("auto-dev-plan.md")
    start = content.index("**Step 1f.4 — Plan revision")
    end = content.index("### Step 1g: Persist Plan")
    return content[start:end]


def test_step1b_checkpoints_after_plan_agent_returns() -> None:
    """Step 1b writes the draft to disk right after the Plan agent returns."""
    section = _step1b_section()
    assert STEP1B_CHECKPOINT_HEADING in section
    window = _after(section, STEP1B_CHECKPOINT_HEADING, span=400)
    assert DRAFT_FILE in window
    assert "write the plan's current text" in window


def test_step1b_checkpoint_fires_before_telemetry_event() -> None:
    """The Step 1b checkpoint write precedes the stage.entered telemetry emit."""
    section = _step1b_section()
    checkpoint_idx = section.index(STEP1B_CHECKPOINT_HEADING)
    telemetry_idx = section.index(STEP1B_TELEMETRY_HEADING)
    assert checkpoint_idx < telemetry_idx


def test_step1b_checkpoint_is_unreviewed_at_capture_time() -> None:
    """The Step 1b checkpoint paragraph notes the draft hasn't been reviewed yet."""
    section = _step1b_section()
    window = _after(section, STEP1B_CHECKPOINT_HEADING, span=700)
    assert (
        "neither Step 1c's ambiguity scan nor Step 1f's review stations have run yet"
    ) in window


def test_step1b_checkpoint_does_not_weaken_exit_time_rule() -> None:
    """The Step 1b checkpoint does not replace/weaken/race the exit-time writes."""
    section = _step1b_section()
    window = _after(section, STEP1B_CHECKPOINT_HEADING, span=800)
    assert (
        "does not weaken, replace, or race the existing Step 1f.3 "
        "blocked-exit draft writes"
    ) in window


def test_step1b_checkpoint_needs_no_new_resume_machinery() -> None:
    """The Step 1b checkpoint paragraph confirms no new resume machinery is needed."""
    section = _step1b_section()
    window = _after(section, STEP1B_CHECKPOINT_HEADING, span=1000)
    assert "Step 1a.0" in window
    assert "supersession guard" in window
    assert "Step 1e" in window
    assert "Step 1g" in window


def test_step1b_checkpoint_skipped_when_step1b_did_not_run() -> None:
    """The Step 1b checkpoint is explicitly skipped when Step 1b did not run."""
    section = _step1b_section()
    window = _after(section, STEP1B_CHECKPOINT_HEADING, span=1200)
    assert "Skip this checkpoint when Step 1b did not run this invocation" in window


def test_step1b_checkpoint_is_best_effort() -> None:
    """The Step 1b checkpoint write is explicitly best-effort/non-blocking."""
    section = _step1b_section()
    window = _after(section, STEP1B_CHECKPOINT_HEADING, span=500)
    assert "best-effort" in window
    assert "do not treat it as blocking" in window


def test_step1f4_checkpoints_after_revision_returns() -> None:
    """Step 1f.4 writes the revised draft to disk right after revision returns."""
    section = _step1f4_section()
    assert STEP1F4_CHECKPOINT_HEADING in section
    window = _after(section, STEP1F4_CHECKPOINT_HEADING, span=400)
    assert DRAFT_FILE in window
    assert "write the plan's current text" in window


def test_step1f4_checkpoint_covers_every_revision() -> None:
    """The Step 1f.4 checkpoint paragraph covers every revision."""
    section = _step1f4_section()
    window = _after(section, STEP1F4_CHECKPOINT_HEADING, span=400)
    assert "returns a new plan text — from a revision —" in window


def test_step1f4_checkpoint_placed_before_exhausted_cycle_event() -> None:
    """Checkpoint sits after the revision paragraph, before the exhausted event."""
    section = _step1f4_section()
    revision_idx = section.index(REVISION_PARAGRAPH)
    checkpoint_idx = section.index(STEP1F4_CHECKPOINT_HEADING)
    exhausted_idx = section.index(EXHAUSTED_CYCLE_HEADING)
    assert revision_idx < checkpoint_idx < exhausted_idx


def test_step1f4_checkpoint_defers_authority_to_blocked_exit() -> None:
    """The checkpoint is not treated as the fully-reviewed, authoritative plan."""
    section = _step1f4_section()
    window = _after(section, STEP1F4_CHECKPOINT_HEADING, span=600)
    assert "not the fully-re-reviewed, authoritative version" in window


def test_step1f4_checkpoint_is_best_effort() -> None:
    """The Step 1f.4 checkpoint write is explicitly best-effort/non-blocking."""
    section = _step1f4_section()
    window = _after(section, STEP1F4_CHECKPOINT_HEADING, span=500)
    assert "best-effort" in window
    assert "do not treat it as blocking" in window


def test_step1a_confirms_checkpoint_origin_treated_as_unreviewed() -> None:
    """Step 1a names both checkpoints and treats checkpoint-origin drafts unreviewed."""
    section = _step1a_section()
    assert CHECKPOINT_ORIGIN_HEADING in section
    window = _after(section, CHECKPOINT_ORIGIN_HEADING, span=600)
    assert "never treated as final or pre-approved" in window
    assert "Step 1b post-generation checkpoint" in window
    assert "Step 1f.4 post-revision checkpoint" in window


def test_step1a_supersession_guard_covers_checkpoint_origin() -> None:
    """The guard is presence-based; no checkpoint-specific variant is needed."""
    section = _step1a_section()
    window = _after(
        section,
        f"an approved `{PLAN_FILE}` always wins over a stale draft.",
        span=700,
    )
    assert "presence-based" in window
    assert "no separate checkpoint-specific guard is needed" in window


# ---------------------------------------------------------------------------
# 13. #2984: Step 1g.1 records the plan's decisions on the ticket's row, and
#     the plan agent is required to emit a `## Non-Goals` section.
# ---------------------------------------------------------------------------

RECORD_COMMAND = "cw dev-queue record-plan-decisions"
STEP1G1_ANCHOR = "**Then record the plan's decisions (#2984, Step 1g.1):**"


def _plan_agent_prompt_section() -> str:
    content = _cmd("auto-dev-plan.md")
    start = content.index("**File enumeration under an explicit `## Files Modified`")
    end = content.index("**Ambiguity pre-flight:**")
    return content[start:end]


def test_step1g1_records_after_write_check_and_before_tracker_post() -> None:
    """The recorder runs after the `test -s` check and before the tracker post."""
    section = _step1g_section()
    write_idx = section.index("Verify the write (`test -s .cw/plan.md`)")
    record_idx = section.index(RECORD_COMMAND)
    post_idx = section.index("**THEN** post the same plan as a comment")
    assert write_idx < record_idx < post_idx


def test_step1g1_runs_only_in_plan_stage_and_names_friction_note() -> None:
    section = _step1g_section()
    window = _after(section, STEP1G1_ANCHOR, span=1400)
    assert "--plan .cw/plan.md" in window
    assert "plan_decisions_not_recorded" in window
    assert "friction_highlights" in window
    assert "run it only here, never from another stage" in window
    assert "does not fail the stage" in window
    assert "exit 3" in window


def test_plan_agent_prompt_requires_non_goals_without_backtick_instruction() -> None:
    section = _plan_agent_prompt_section()
    assert "## Non-Goals" in section
    window = _after(section, "**Non-Goals (required).**", span=700)
    assert "must NOT do" in window
    assert "friction BLOCK" in window
    # Plan entries never feed the fix-loop token guard, so the plan agent is
    # not told to phrase non-goals around backticked tokens.
    assert "backtick" not in window.lower()


def test_review_orientation_does_not_record_plan_decisions() -> None:
    """The review stage never records: only the plan stage's Step 1g.1 does."""
    review = _cmd("auto-dev-review.md")
    orientation = review[: review.index("### Step 3a")]
    assert "record-plan-decisions" not in orientation
    assert "record-plan-decisions" not in review
