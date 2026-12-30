# RFC 0029 — One review loop

## Summary

cw has two review loops. `review.convergence: blocking`, the default, re-runs the full reviewer roster over the whole branch diff after every fix cycle and stops once no MUST_FIX survives. `review.convergence: clean` reads the whole diff once, reviews only the change since the prior round after that, and stops on a clean round. The delta rounds RFC 0022 built exist only in the second loop, and the default never reaches them.

This RFC removes the first loop. The clean loop becomes the only one, for dispatched rows and for runs with no dev-queue row. The independent confirm round becomes opt-in, so removing the old default adds no second vendor and no extra round for anyone who did not ask for one. The `review.convergence` key is retired.

## Motivation

Nine days of local history, 728 Claude-lane review sessions and 4,390 reviewer transcripts:

- Every one of the 728 sessions ran `blocking`. `cw review converge basis` and `cw review converge roster` were never called. The delta path shipped and nothing used it.
- One review session is one round. Single tickets took four to seven rounds, each with about eight reviewer runs, each run reading a diff of several hundred KB.
- Reviewer cost per review session rose from 1.18M to 4.13M input-token equivalents. Larger diffs and a higher effort setting explain part of that rise. The full reread multiplies both: at a fixed diff size and effort, cost per reviewer run was flat across nine releases, so the growth is rounds times roster times diff.
- Review was 59% of pipeline stage cost over the window.

RFC 0022 named this: "The review loop does the opposite of its intent." Its fix landed behind an opt-in mode. The two loops also cost upkeep: roughly 40 source modules branch on the mode (35 to 52, by a narrow or a broad grep), 61 test files reference it, and `auto-dev-review.md` alone carries 46 mentions of one mode or the other.

Three things only the blocking loop does today, and what this RFC does about each:

- **A run with no dev-queue row.** The clean loop refuses it (`DISPATCH_REFUSAL`). `/guided-issue` states "Review is blocking here, whatever `cw review converge config` prints". `/prep-pr` already runs the clean loop without a row, on a ledger keyed by branch with no confirm round. Epic I gives every rowless run that shape.
- **No second vendor.** The clean loop's confirm round defaults to the vendor the loop is not on, and parks `confirm_backend_unavailable` when that vendor is missing. Blocking has no confirm round. Epic I makes confirm opt-in.
- **A lane with no review stage.** Under clean, finalize parks it for want of a ledger. Epic I exempts it.

What a user who never set the key will notice: a re-review reads the change since the last round instead of the whole diff; a small fix always gets a delta round, where the blocking loop sometimes skipped re-review; a review stops on a clean round, with the clean loop's cap of 8 fix cycles in place of 5. One known gap in the clean loop would become everyone's: a row regressed to impl from a `review_not_converging` stop carries no findings to the IMPL run (#4278). B1 does not land until that is fixed. Nothing is added to the default path: no new round, no new prerequisite, no new setting. The decision to remove the old default is the maintainer's, recorded here and in the ADR ticket S1 writes.

## Design

The work is in two halves. Epic I makes the clean loop able to stand in for every case the blocking loop serves. Epic II removes the blocking loop once nothing needs it. The first half is safe to ship alone: each ticket widens what the clean loop accepts and changes nothing for a client still on `blocking`.

### Epic I — The clean loop covers every review

Three gaps keep the clean loop from being the only loop.

Rowless runs. An interactive `/auto-dev-review`, a `/guided-issue` review phase and a bare headless spawn have no dev-queue row, and the clean loop refuses them. `/prep-pr` solved this for itself with `cw review converge init --no-confirm` and a ledger keyed by branch. This epic lifts that from a `/prep-pr`-only path to the rule for any run with no row. Such a run never runs a confirm round, whatever the client configures, because the confirm round reads the row.

Confirm. `review.confirm_backend`, when unset, resolves to the other vendor. This epic makes unset mean `none`. A client that wants the second, independent read sets `confirm_backend` to the vendor its loop is not on, as today. A value in the loop's own family still runs no round (`has_independent_confirm`), which the stage docs do not say yet (#4281). This rewords RFC 0022 D-R1 ("two full reads, bounded") to one full read plus delta rounds, with the second read by choice.

No review stage. A lane whose pipeline has no review stage never writes a ledger, so finalize Step 4.0b parks its rows. That lane shape is the user's choice, and under the blocking default it ships. The tip check applies only where a review stage exists.

### Epic II — Remove the blocking loop

Two steps, kept apart on purpose. The first is small and changes behavior: the `convergence` field goes, every reader sees the clean loop, and a config or context written by an older cw still loads. The second is large and mechanical: the dead blocking branches come out of the remaining modules and their tests. Splitting them keeps the risky change in a small diff and the big diff free of behavior.

Version skew decides one detail. A worker loads its stage docs from its own worktree and runs the installed `cw`, and the two can differ by a release. A stage doc from before this RFC reads `convergence` from `cw review converge config` and treats a missing value as `blocking`. So `converge config` keeps printing `"convergence": "clean"` as a constant. An old doc then takes its clean path, which exists, and a new doc ignores the field.

The stage docs and skills then drop every "if blocking / if clean" passage, the sparse-feedback skip, the fork-point diff base and the five-cycle `review_blocked` exit. The reviewer roster rules and the reviewer prompt contract are not touched.

## Phasing

| Wave | Record | Epic I | Epic II |
|------|--------|--------|---------|
| 0 (seam) | S1 — ADR and RFC amendments | | |
| 1 | | A2 · A3, then A1 | |
| 2 | | | B1 — behavior switch |
| 3 | | | B2 · B3 · B4 |

## Resolved decisions

Firm leans, decided to unblock sprint breakout. Each is reversible at ticket-hardening if the code contradicts it.

- **D-1 — One review loop.** The clean convergence loop is the only review loop: one full round, then delta rounds until a round is clean. `review.convergence` is removed and the blocking loop is deleted, not kept as an opt-out.
- **D-2 — Rowless runs use the same loop.** A run with no dev-queue row (interactive, guided, bare headless) runs the clean loop on a ledger keyed by branch, as `/prep-pr` does, and is never refused for lacking a row. `/guided-issue` keeps its own stops and fix cap.
- **D-3 — A rowless run has no confirm round.** Whatever `review.confirm_backend` says, a run with no row runs none, and its ledger records that.
- **D-4 — Confirm is opt-in.** An unset `review.confirm_backend` resolves to `none` on every loop backend. `codex` and `claude` keep their meaning. No install needs a second vendor to review.
- **D-5 — No review stage, no tip check.** A lane whose pipeline has no review stage passes finalize Step 4.0b without a ledger. The large-ticket approval park on such lanes (#2779) is unchanged.
- **D-6 — The retired key is stripped with a warning.** A `clients.yaml` that still carries `review.convergence`, with either value, loads; the key is dropped with one warning per process. Precedent: the retired `default_merge_delta_confirm` key. A load error would stop every client on upgrade.
- **D-7 — `converge config` keeps reporting `convergence: clean`.** The field stays in the command's JSON as a constant so a stage doc from before this RFC takes its clean path. Removing the field is out of scope.
- **D-8 — Rows in flight get one review.** A row reviewed by the blocking loop and finalized after upgrade has no ledger, parks once with `no_clean_round`, and converges after one requeue to review. No migration writes a ledger for it.
- **D-9 — Behavior first, deletion second.** The behavior switch (B1) and the removal of dead branches (B2) are separate tickets, in that order.
- **D-10 — The clean loop's stops apply.** The fix-cycle cap is `review.max_cycles` (default 8) and a loop that stops improving ends as `review_not_converging`. The five-cycle `review_blocked` exit and the sparse-feedback skip are removed.
- **D-11 — Ships as a breaking change in a normal release.** A `feat!` commit and a changelog entry that names what a default user will notice. It does not wait for 2.0.

## Tickets

### S1 — Record the decision: ADR and RFC amendments

- **Epic:** none
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** Removing a default changes what every user gets without choosing it, and the project rule on operating choices asks for the decision behind such a change to be named. RFC 0022 D-R1 says a ticket gets two full reads, and RFC 0026's guided run says its review is blocking; both are reworded by this RFC.
- **Scope:** D-1, D-2, D-4, D-11
- **Acceptance:**
  - A new ADR states that cw has one review loop, that the independent confirm round is opt-in, who decided it and what a user who never set `review.convergence` will notice.
  - `docs/adr/README.md` lists the ADR.
  - RFC 0022 carries a dated amendment that replaces D-R1 with one full read plus delta rounds and the second read by choice.
  - RFC 0026 carries a dated amendment saying the guided review phase uses the one loop.
  - No source file, stage doc or skill changes in this ticket.

### A2 — The confirm round is opt-in

- **Epic:** I
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** S1
- **Context:** `resolve_confirm_backend` turns an unset `review.confirm_backend` into the vendor the loop is not on, so a clean client with one vendor parks every ticket `confirm_backend_unavailable`. The blocking loop has no confirm round, so the default user has none today.
- **Scope:** D-4
- **Acceptance:**
  - An unset `review.confirm_backend` resolves to `none` for a `claude-native`, `codex` and `opencode` loop, and the ledger converges on the loop alone.
  - An explicit `codex`, `claude` or `none` behaves as before this ticket.
  - `cw review converge config` and `cw doctor`'s `review-convergence` check report the resolved value, and doctor no longer tells a lane with the key unset that it needs a second vendor.
  - The review history and the PR sign-off say that no confirm round ran and do not call the default an opt-out.
  - `config/CONFIG_REFERENCE.md` and `docs/INSTALL.md` say that reviewing needs no second vendor and how to turn the confirm round on.
  - The confirm step in `auto-dev-review.md` and its appendix no longer name `codex` as the default, and say that a confirm backend in the loop's own family runs no round (#4281).
  - A test pins the arguments and ledger for the key omitted and for each explicit value.

### A3 — A lane with no review stage passes the finalize tip check

- **Epic:** I
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** S1
- **Context:** Finalize Step 4.0b requires a converged ledger in clean mode, and a lane with stages such as plan, impl, finalize never writes one, so `cw doctor` warns that its rows will park. Under the blocking default that lane ships.
- **Scope:** D-5
- **Acceptance:**
  - A row on a lane whose resolved pipeline has no review stage reaches finalize and is not parked `review_tip_check: stale (no_clean_round)`.
  - A row on a lane that has a review stage and no converged ledger still parks as today.
  - The large-ticket park on a lane with no review stage (#2779) is unchanged.
  - `cw doctor` no longer warns for a clean client's lane that has no review stage.

### A1 — Rowless runs use the clean loop

- **Epic:** I
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** A2
- **Context:** `cw review converge config` returns `dispatch_refusal` for a clean client with no ticket id, so interactive `/auto-dev-review`, the `/guided-issue` review phase and a bare headless spawn only work in blocking mode. `/prep-pr` already runs the clean loop with `--no-confirm` on `.cw/prep-pr-convergence.json`, and `converge init` rejects `--no-confirm` on any other ledger.
- **Scope:** D-2, D-3
- **Acceptance:**
  - An interactive `/auto-dev-review` on a clean client with no dev-queue row runs the clean loop on a ledger keyed by branch and is not refused.
  - A headless run with no ticket id does the same and no longer exits `agent_block` with the dispatch message.
  - The `/guided-issue` review phase uses that loop; its stops, its fix cap and its wording to the user about what was reviewed stay correct.
  - A rowless run records no confirm round whatever `review.confirm_backend` is set to.
  - After a fix cycle a rowless run reviews the change since the prior round when the basis is trusted, and falls back to a full round with a recorded reason when it is not.
  - `/prep-pr` behaves as before this ticket.
  - A dispatched row's review is unchanged by this ticket.

### B1 — Clean is the only value: remove `review.convergence`

- **Epic:** II
- **Wave:** 2
- **Sprint:** 2
- **Depends on:** A1, A2, A3
- **Context:** `ReviewConfig.convergence` defaults to `blocking` and is stamped into `.claude/cw-context.json`, where `cw review converge config` reads it. Stage docs written before this RFC branch on that command's `convergence` field and read a missing value as `blocking`.
- **Scope:** D-1, D-6, D-7, D-8, D-9, D-11
- **Acceptance:**
  - `ReviewConfig` has no `convergence` field, and `review.engine` no longer checks it.
  - A `clients.yaml` that carries `review.convergence` with either value loads; the key is dropped with one warning per process that names the key and says there is one review loop.
  - A cw context written by an older cw that says `blocking` is read as the one loop, and the context schema version is bumped.
  - `cw review converge config` prints `"convergence": "clean"` for every context.
  - A dispatched review on a `claude-native`, `codex` and `opencode` lane runs the clean loop for a client that never set the key.
  - A row with no ledger that reaches finalize parks once with `no_clean_round` and converges after one requeue to review; a test covers it.
  - A row regressed to impl from a `review_not_converging` stop delivers the ledger's open findings to the IMPL run on the `claude-native` and codex lanes; #4278 is fixed before this ticket merges or by it.
  - The `cw review converge suppress` example every review now follows passes the `{"verdict": ...}` payload the command requires (#3923).
  - The changelog entry is marked breaking and lists what a user who never set the key will notice.
  - Dead blocking branches may remain in modules this ticket does not need to touch; B2 removes them.

### B2 — Delete the blocking branches

- **Epic:** II
- **Wave:** 3
- **Sprint:** 2
- **Depends on:** B1
- **Context:** After B1 no reader can see a blocking mode, but about 40 source modules and 61 test files still carry branches, parameters and fixtures for it. This ticket is deletion only.
- **Scope:** D-1, D-9, D-10
- **Acceptance:**
  - No module under `src/cw` branches on a convergence mode: `is_clean` and its equivalents are gone, apart from the legacy-key strip and the constant `converge config` field.
  - The codex fix loop, the opencode review path, the must-fix override and the review recipes have one path each where they had two.
  - Tests that existed only to cover the blocking path are deleted, and tests parametrized over both modes cover the one loop.
  - No observable behavior changes: every command prints what it printed after B1 for the same inputs.
  - Coverage floors and the patch-coverage gate pass without lowering a floor.

### B3 — Stage docs and skills describe one loop

- **Epic:** II
- **Wave:** 3
- **Sprint:** 2
- **Depends on:** B1
- **Context:** `auto-dev-review.md`, `auto-dev-finalize.md`, `auto-dev.md`, `prep-pr.md`, the review appendix and the `cw-orchestration`, `guided-issue`, `orchestrate-sprint` and `cw-queue-peek` skills each describe both loops. The stage docs are size-pinned and inventoried, and a worker loads them from its own worktree.
- **Scope:** D-1, D-2, D-10
- **Acceptance:**
  - No stage doc or skill tracked under `.claude/` tells a session to branch on `blocking` or `clean`.
  - The sparse-feedback skip, the fork-point diff base passage and the five-cycle `review_blocked` exit are removed from the stage docs.
  - `guided-issue` no longer says its review is blocking, and the `cw-orchestration` state map has one entry for a review that hit its cap.
  - The reviewer roster rules and the reviewer prompt contract are unchanged.
  - Each changed stage doc is smaller than before, its size pin is lowered to the new size, and the stage-doc rule inventory is regenerated.
  - A dispatched review, an interactive review and a guided review each complete from the new docs against the installed cw.

### B4 — Contract and operator docs describe one loop

- **Epic:** II
- **Wave:** 3
- **Sprint:** 2
- **Depends on:** B1
- **Context:** `docs/headless-contract.md`, `config/CONFIG_REFERENCE.md`, `docs/INSTALL.md`, `docs/dispatch-runbook.md`, `docs/events.md` and ADR-0021 describe `review.convergence` and what each mode does.
- **Scope:** D-1, D-4, D-6
- **Acceptance:**
  - `config/CONFIG_REFERENCE.md` no longer documents `review.convergence` as a setting and says the key is retired and stripped.
  - `docs/headless-contract.md` describes one review loop and its exits.
  - `docs/dispatch-runbook.md` has one procedure for each review park where it had one per mode.
  - `docs/INSTALL.md` and `docs/events.md` carry no blocking-mode text.
  - ADR-0021 says the confirm round it covers runs only for a client that opted in.

## References

- `src/cw/models/client.py:501` — `convergence: Literal["blocking", "clean"] = "blocking"`, the default this RFC removes; `:559` the engine validator that reads it; `:569` `is_clean`; `:582` `to_context`, which stamps it.
- `src/cw/context_schema.py:175` — `CW_CONTEXT_SCHEMA_VERSION = 29`, bumped by B1.
- `src/cw/cli/review/converge.py:123` — `DISPATCH_REFUSAL`, the rowless refusal A1 removes; `:241` `dispatch_refusal`; `:121` `_PREP_PR_LEDGER_RELATIVE_PATH`; `:437` `--no-confirm`, valid only with the `/prep-pr` ledger; `:308` `load_convergence_config`, which reads the stamped context.
- `src/cw/review_convergence/_backend.py:45` — `resolve_confirm_backend`, where unset becomes the other vendor (A2).
- `src/cw/review_convergence/_basis.py` — the delta basis, reachable only from the clean-mode ledger.
- `src/cw/review_convergence/_store.py:38` — the ledger at `<worktree>/.cw/review-convergence.json`.
- `src/cw/doctor/review_convergence.py:1` — the per-lane check that warns on a lane with no review stage and on a missing second vendor.
- `src/cw/executor/_capabilities.py:39` — all three harnesses declare `clean_mode_review`.
- `.claude/commands/auto-dev-review.md:31` — the clean-mode run-start guard; `:60` the clean-mode head; `:654` the sparse-feedback gate; `:703` the confirm step.
- `.claude/commands/auto-dev-finalize.md:189` — Step 4.0b, the clean-mode final-tip check.
- `.claude/commands/prep-pr.md:396` — the rowless clean loop `/prep-pr` already runs.
- `.claude/skills/guided-issue/SKILL.md:420` — "Review is blocking here, whatever `cw review converge config` prints".
- `docs/rfcs/0022-worker-context-cost.md:83` — D-R1, two full reads; `:262` R2, delta rounds specified for clean mode only.
- `docs/adr/0021-claude-confirm-spend-is-uncapped-by-decision.md` — confirm spend has no cap.
- `config/CONFIG_REFERENCE.md:75` — the `review` row; `:1180` the all-codex lane's confirm prerequisite.
- `tests/test_stage_doc_size_pins.py:273` — the stage-doc size pins B3 lowers.

## Handoff Brief

**Authored:** 2026-12-30 at 464ae698
**Exit:** 1 sprint block

### Decisions

D-1 to D-11 under "Resolved decisions" above are the decisions; they are not repeated here. Rationale for the three the maintainer made in dialogue:

- **D-1, D-2 — one loop, rowless included.** Chosen over keeping the old loop for interactive and guided runs because that keeps both loops in the stage docs. Reverses at: never, short of a new RFC.
- **D-4 — confirm opt-in.** Chosen because it is the only default under which removing the blocking loop adds nothing to any user's default path. Reverses at: a new RFC, with a measured confirm-round catch rate.

### Rejected approaches

- **Flip the default, keep `blocking` as an opt-out** — carries both loops for good.
- **Remove blocking for dispatched rows only** — interactive and guided keep the old loop under another name, so most of the stage-doc text survives.
- **Rowless runs must enqueue to be reviewed** — reverses RFC 0026's guided first run.
- **Confirm defaults to the other vendor** — a new prerequisite and a new round for every user who never chose them.
- **Confirm default follows the client's lanes** — a resolver that reads lane config and a default that differs per client; and a same-vendor confirm runs no round today, so the fallback half of it would be new behavior.
- **Teach the blocking loop to do delta rounds** — a second implementation of the same thing.
- **Reject a config that still carries the key** — stops every client loading on upgrade.

### Evidence

- 728 of 728 Claude-lane review sessions in nine days read `convergence: blocking` from their context; `cw review converge basis` and `converge roster` were called zero times.
- The diff a reviewer read matched the size of the merged PR patch, so the diff base is right and the cost is rounds times roster times diff, not a wrong base.
- At a fixed diff size and effort level, cost per reviewer run was flat across nine releases.
- No clean-mode review had run locally when this was written. The first ones are the reviews of the tickets filed just before it.
- File and line references are under "References" above.

### Do not re-adjudicate

- **Cut from scope:** measuring how often a confirm round catches what delta rounds missed (that is #4676's ground); any change to the reviewer roster or reviewer prompts; removing the constant `convergence` field from `converge config` (D-7); whether a re-entered codex loop's first cycle is a delta read (#4130), which S1's amendment to RFC 0022 D-R1 must leave open; a confirm round for standalone `/prep-pr` (#2792), which D-3 supersedes.
- **Deferred:** whether a rowless ledger shares the `/prep-pr` ledger path or gets its own → A1's hardening. Whether B2 needs splitting by lane → B2's plan stage, from the real diff size.
- **Exit choice:** sprint block, because this rewords two RFCs and the headless contract and the tickets have a merge order.

### Orchestrator brief

- **Drives:** `/sprint-buildout docs/rfcs/0029-one-review-loop.md`, then the tickets through `cw dev-queue` in wave order.
- **Gates:** `sprint-buildout`'s own approve gate. #4278 and #3923 land before B1. B2 is ordered after the RFC 0028 tickets that rework the codex review and confirm paths (#4603, #4609, as reported by the pull-in scan; confirm at dispatch). B1 does not merge until a delta round has been seen working in a dispatched review on this machine (`cw review history <T> -c <C>` shows a round with a delta basis). Any operator-only gate a lane configures.
- **Terminal state:** `review.convergence` is gone from config, context and docs; one loop in the stage docs; the ADR is accepted; a `clients.yaml` that still names the key loads with a warning.

## Issues

Issues: [milestone 34](https://github.com/mattwwarren/claude-workspace/milestone/34), epics #4677 (I) and #4678 (II).

- **Sprint 1:** #4679 (S1), #4680 (A2), #4681 (A3), #4682 (A1)
- **Sprint 2:** #4683 (B1), #4684 (B2), #4685 (B3), #4686 (B4)

Pulled in: #3923, #4278 and #4281.
