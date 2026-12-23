# Training approvals apply once, and the dispatcher enforces stage stops

**Status:** Accepted
**Driven by:** #4447 (RFC 0026 decision D-3)
**Amends:** [ADR-0020](0020-the-operator-is-the-orchestrator-session.md)

## Decision

While an owner is training a repository, each approval must release one stop and
change no setting. cw must offer to change future settings only after a complete
guided run. A stop at a queue stage boundary must be enforced by the dispatcher;
a skill can guide the choices inside a phase but cannot be what holds the queue.

This record states requirements. Which of them the code meets today is listed
under "Current state and enforcement".

## Invariant

1. One approval must release one stop, for one ticket and one stage. It must
   change no lane or client setting.
2. Changing future settings must be offered only after a complete guided run,
   never after a partial, failed or abandoned one.
3. The settings diff must be previewed before it is saved. Declining or
   dismissing the offer must leave settings unchanged.
4. A stop at a queue stage boundary must be enforced by the dispatcher. A skill
   or prompt must never be the only enforcement of a queue stop, with one
   exception: the orchestrator not releasing a stop through an explicit CLI
   command (see "Who may cross a stop") is an ADR-0020 conduct rule that cw does
   not have to enforce.
5. No automatic recipe releases a human hold.

## What this means for callers

### Who may cross a stop

- **Callers cw can identify** (worker results, recipes, timers and any command
  run in a headless worker context) must check the stops and must not cross
  them.
- **An explicit operator CLI `cw dev-queue requeue --stage`, `add --stage` or
  `add --adopt-pr`** counts as a release of the one stop before the stage it
  names, for that ticket only.
- **If that command would also cross an earlier unreleased stop**, it must
  refuse, for every caller: one approval releases one stop. For `requeue` the
  earlier stops are those between the row's current stage and the named one; a
  row that `add` creates has crossed none, so every stop before the named stage
  counts.
- **The orchestrator must not run these commands across an owner's stop.** That
  is an ADR-0020 conduct rule. cw does not have to enforce it on the CLI: a
  command run outside a headless worker context counts as the operator's.

### Modules

- `src/cw/dispatch/routing/__init__.py` and `stage_walk.py`: every route that
  advances a stage must check the stops, including a result that spans several
  stages.
- `src/cw/dispatch/claim/spawn.py`: the claim-time approved-plan bypass
  advances a PLAN row to IMPL before any worker runs, so no result is routed.
  It must check the stop before implementation before advancing.
- `src/cw/dispatch/review_gates.py` and `src/cw/queue_rows.py`: where stop
  policy is resolved for a row.
- `src/cw/dev_queue/approval.py`: an approval must advance no row but the one it
  names.
- `src/cw/dev_queue/requeue/stage_gate.py`: a forward
  `cw dev-queue requeue --stage` moves a row with no worker result to route, so
  it must apply the rules above itself. Those rules must keep the documented
  step after `approve --override-must-fix` working: the override is stamp-only,
  and `requeue --stage finalize` is a human step on a ticket with a finalize
  hold, operator signoff or `scope_hint: large`. That command releases the stop
  before finalize. The approved plan the command requires for IMPL is not a stop
  check.
- `src/cw/dev_queue/direct_entry.py`: finds the first unreleased stop a direct
  move would cross. The three commands above share it.
- `src/cw/dev_queue/crud.py`: `cw dev-queue add --stage` can create a row at a
  later stage, so the same rules must apply to it.
- `src/cw/adopt_pr.py`: an adopted row enters directly at IMPL or REVIEW, so the
  same rules must apply, with its entry stage as the named stage.
- `src/cw/reconcile/gate_recipes.py`: recipes release worker-reported parks,
  never a hold the owner set.
- `src/cw/models/orchestrator_config/lane.py`: where a lane's stops are
  declared.
- The `.claude/commands/auto-dev*.md` commands: they may pause and explain
  within a phase, and must not claim to enforce a queue stop.
- `src/cw/cli/guided_offer.py` and `src/cw/guided_automation.py`: the offer
  (#4424), its preview, and the writer that a person runs.

## Current state and enforcement

Part of this holds today:

- The stops before implementation and review (`impl_gate`, `review_gate`, #4420)
  are checked where a row's stage advances. The dispatcher parks the row, an
  automatic approve leaves it parked, and one human approve releases one stop.
- The older stops (`finalize_gate`, `signoff`) act only at the REVIEW to
  FINALIZE boundary. The routes that advance a stage from a worker's result
  check them there. A ticket marked `scope_hint: large` is held there too.
- Ordinary plan and review approval parks come from worker reports. The two
  recipes that release them (`auto_adopt_clean_plan` and
  `auto_approve_clean_review`) are on by default. Turning a recipe off does not
  make a successful stage pause.
- An automatic approve does not release a finalize hold, and it routes a row
  that needs signoff to `AWAITING_OPERATOR_SIGNOFF` instead of advancing it.
- `cw dev-queue requeue --stage`, `add --stage` and `add --adopt-pr` check every
  stop they would cross, `finalize_gate`, `signoff` and `scope_hint: large`
  included (B2, #4423). An operator's command releases the stop before the stage
  it names and refuses at an earlier one.
- In a headless worker context the three commands release nothing, so a worker
  cannot use them to pass a stop (#4423).

- After a complete `/guided-issue` run, cw offers once to automate stages
  (#4424). A PR run is complete only when its required checks finished green.
  `cw guided preview` shows the settings diff. `cw guided apply` saves exactly
  that diff, and a dispatch worker cannot run it. That the session leaves
  `apply` and `undo` to the person is a rule of the skill, not enforced by cw.

Enforcement:

- `TestApproveTicketLockedForceHold` in `tests/test_dev_queue.py` pins that an
  automatic approve leaves a finalize hold in place.
- `tests/test_stage_stops.py` and `tests/test_dispatch_stage_stops.py` pin the
  stops before implementation and review.
- `tests/test_dispatch_stage_stops.py::TestOneReleaseOneStop` pins one-time
  approvals across retries, restarts and recovery (#4423).
- `tests/test_cli_guided_offer.py` pins that a partial, failed or abandoned run
  gets no offer, that the offer is claimed once, and that dismissing it leaves
  `clients.yaml` unchanged (#4424).
  `tests/test_dispatch_stage_stops.py::TestAutomatedPlanAndReview` pins that the
  next ticket meets the saved stops.
- `tests/test_dev_queue_direct_entry.py` pins the direct-entry rule for an
  operator and a worker. `tests/test_stage_stops.py` also pins that only a CLI
  command can say a person asked.

## Relation to other ADRs

- **ADR-0020** is amended: this extends ADR-0020 decision item 2, the gates the
  human explicitly opted into. Item 2 lists no stop before implementation or
  review. Training stops the owner selects are gates of that kind, so the
  orchestrator notifies the human and does not approve or release them. Routine
  in-scope gates stay with the orchestrator.
- **[ADR-0005](0005-single-state-lock.md) and
  [ADR-0019](0019-lock-hierarchy-and-no-subprocess-under-sessions-lock.md)**
  apply unchanged. Stop state must be durable queue state under the existing
  lock order, and evaluating a stop must run no subprocess under
  `sessions_lock`. The existing stage-advance gates run git while holding it
  today (#4230).
- **[ADR-0011](0011-ticket-status-transitions-through-one-seam.md)** applies
  unchanged. Parks and releases must go through `transition_task_status`.
- **[ADR-0014](0014-timers-never-destroy-work.md)** applies unchanged. No stop
  or offer may expire or resolve on a timer.
- **[ADR-0012](0012-cw-never-grants-github-review-approvals.md)** is not
  touched. These approvals are cw queue gates, never GitHub review approvals.
- **[ADR-0006](0006-reaping-is-gated-by-an-authority.md)** is not touched.
  Automatic recovery of a dead session must not carry a row past a stop.
- **[ADR-0026](0026-new-pr-workflows-leave-merging-to-a-human.md)** covers the
  merge. Nothing offered or approved here may change merge settings.

Evidence recorded for a reviewed head (`review_approved_sha`) may be read again
for that same head. That is the same approval, not a second one.

## Consequences

- An owner will approve the same kind of stop again on every training ticket
  until they finish a guided run and choose otherwise. That repetition is
  intended.
- Every new route that advances a stage has to check the stops, and needs a
  test that it does.
- A held row must wait indefinitely, stay visible, and never be cleared
  automatically.

## Alternatives considered

- **Stops enforced only by a skill or prompt.** Rejected: the skill may not be
  running when a worker finishes, and the dispatcher would advance the row.
- **"Approve once, remember for next time".** Rejected: it turns a decision
  about one ticket into a setting nobody previewed.
- **Offering automation in the middle of a run.** Rejected: the owner has not
  yet seen the stages they would be automating.
- **Saving settings on dismissal or timeout.** Rejected: silence is not
  consent.
- **A second dispatcher or a new policy service for training.** Rejected: the
  queue already holds durable per-row state, and
  [ADR-0028](0028-one-dispatcher-per-state-directory.md) keeps one dispatcher.

## Referenced by

- #4447, #4420, #4423, #4424, #4449, RFC 0026 (D-3), ADR-0020, ADR-0026
