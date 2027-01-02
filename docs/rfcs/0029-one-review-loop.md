# RFC 0029 — One review loop

## Summary

cw has two review loops. `review.convergence: blocking`, the default, re-runs the full reviewer roster over the whole branch diff after every fix cycle and stops once no MUST_FIX survives. `review.convergence: clean` reads the whole diff once, reviews only the change since the prior round after that, and stops on a clean round. The delta rounds RFC 0022 built exist only in the second loop, and the default never reaches them.

This RFC leaves one loop, and makes that loop simpler before it becomes everyone's. The clean loop rests on one rule: finalize ships only a commit that a clean round reviewed. Today a commit made after the last clean round either parks the row for an operator or goes through one of several special rounds, each with its own proof and each needing a second vendor. This RFC replaces those with one behavior: the row goes back to review by itself and the loop runs its next round. Then the blocking loop is removed, the independent confirm round becomes opt-in, and the `review.convergence` key is retired.

## Motivation

Nine days of local history, 728 Claude-lane review sessions and 4,390 reviewer transcripts:

- Every one of the 728 sessions ran `blocking`. `cw review converge basis` and `cw review converge roster` were never called. The delta path shipped and nothing used it.
- One review session is one round. Single tickets took four to seven rounds, each with about eight reviewer runs, each run reading a diff of several hundred KB.
- Reviewer cost per review session rose from 1.18M to 4.13M input-token equivalents. Larger diffs and a higher effort setting explain part of that rise. The full reread multiplies both: at a fixed diff size and effort, cost per reviewer run was flat across nine releases, so the growth is rounds times roster times diff.
- Review was 59% of pipeline stage cost over the window.

RFC 0022 named this: "The review loop does the opposite of its intent." Its fix landed behind an opt-in mode. The two loops also cost upkeep: 22 source files read the mode, 61 test files reference it, and `auto-dev-review.md` alone carries 46 mentions of one mode or the other.

### The clean loop is one rule and a stack of exceptions

The rule is `evaluate_tip`: accept the tip only when what is pushed is exactly what was last reviewed clean. The blocking loop has no such rule, so a commit made after review ships unreviewed there.

The rule alone would stop every row that gains a commit after its last clean round. Finalize does make such commits: a conflict resolution when the default branch moved, a quality gate's autofix, a changelog entry from `/ship-it`. So each kind of commit got its own way past the rule:

- A merge of the default branch that git itself would write is tolerated (ADR-0022, `_merge_tolerance.py`).
- A merge that carries a conflict resolution gets a `delta-confirm` round over the resolution alone (#2980, `_resolution.py`), run from inside finalize.
- A commit that is only the repository's autofix gets the same round, after cw rebuilds the tool from the default branch's lockfile in a scratch tree and proves the bytes match (#3729, `autofix_only.py`).
- A changelog repair carries the clean commit forward under a tree proof (#2921, #3375).
- Anything else parks the row as `review_tip_check: stale` until someone runs `cw dev-queue requeue <T> -c <C> --stage review`.

The second and third of these run only when the ledger has an independent confirm backend (`has_independent_confirm`). So a client with one vendor gets the park for every one of those commits, and making the confirm round opt-in would give every default user that park.

The fallback behind all of them already does the right thing: the requeue runs an ordinary review round, a delta round when the basis allows. What stands in front of it is a park and an operator command. Dispatch already returns a blocked finalize row to impl by itself, with a cap (`_route_stage_failure`, sub-rule 5a). This RFC adds the sibling rule for a moved tip and removes the special rounds that then have no caller.

### What only the blocking loop does today

- **A run with no dev-queue row.** The clean loop refuses it (`DISPATCH_REFUSAL`). `/guided-issue` states "Review is blocking here, whatever `cw review converge config` prints". `/prep-pr` already runs the clean loop without a row, on a ledger keyed by branch with no confirm round. Epic I gives every rowless run that shape.
- **No second vendor.** The clean loop's confirm round defaults to the vendor the loop is not on, and parks `confirm_backend_unavailable` when that vendor is missing. Blocking has no confirm round. Epic I makes confirm opt-in.
- **A lane with no review stage.** Under clean, finalize parks it for want of a ledger, and the review-recipe repair fence refuses it for the same reason. Epic I exempts it.
- **An operator override on the default codex lane.** `cw dev-queue approve --override-must-fix` is reachable from two parks, `codex_must_fix_findings` and `review_confirm_must_fix`. On a clean client it needs a ledger, and the default codex lane (fix loop off) writes none when its first review finds a MUST_FIX. Epic I records that round.

### What a user who never set `review.convergence` will notice

What a review reads:

- On a `claude-native` lane a re-review reads the change since the last round instead of the whole diff, and the diff is taken from the merge base with the default branch where the blocking loop used the branch's fork point. The codex fix loop already reads the change since its last cycle under either loop, and the opencode loop keeps reading the whole diff each round (RFC 0022 D-R6 stands); neither changes.
- A small fix is always re-reviewed, where the blocking loop sometimes skipped the re-review.

How a review ends:

- On a `claude-native` lane a review ends on a clean round, the cap is `review.max_cycles` fix cycles (default 8) in place of 5, and a loop that stops improving ends as `review_not_converging`.
- The codex fix loop keeps its cap of 5 cycles per run. A codex or opencode review can now also end as `review_not_converging`.
- A codex review that ends clean with commits it has not pushed is refused, where it is refused today only with the fix loop on.

What finalize ships:

- Finalize ships only a commit that a clean round reviewed. A commit made after that round is reviewed before it ships, where the blocking loop shipped it unreviewed: dispatch returns the row to review by itself. On a `claude-native` lane that round reads the new commit's change; on a codex or opencode lane it reads the whole diff.
- Three parks come with that rule. A row that has been returned twice parks for a requeue; the count is shared with the existing return from finalize to impl, so a moved tip uses up that budget too. A tip check that cannot fetch the branch parks until the fetch works. A row that carries `scope_hint: large` parks for its operator and is not returned.
- A large-tier row that was approved and whose tip then moves by a merge of the default branch that carries a conflict resolution needs a new approval after the returned review. Under the blocking loop the approval survived such a merge. A large row that gains any other commit after its approval parks for its operator at finalize Step 4.0, as it does today.
- A merge of the default branch that git itself would write is no longer treated as a change by the review sign-off check, the review staleness gate or the large-ticket sign-off release. `review.default_merge_tolerance: false` keeps the strict reading.

What is posted and filed:

- On a `claude-native` lane every review that completes posts one review-history comment on the ticket, and a `review_not_converging` stop posts one too.
- On a codex lane with the fix loop on, and on an opencode lane, findings a review deferred are filed in the ticket's `review-debt` issue at finalize, and finalize blocks as `review_debt_unfiled` when that filing fails.
- A review whose ledger is missing or disagrees with the row records no sign-off attestation.
- The result a review reports carries five more fields that describe the loop.

The override, on a codex lane:

- `cw dev-queue approve --override-must-fix` refuses a verdict that carries a never-deferrable `coverage.*` or `acceptance.*` MUST_FIX, which it let through under the blocking loop.
- A row parked `codex_must_fix_findings` before the upgrade has no ledger, so the override refuses it until the row has been reviewed once more (`cw dev-queue requeue <T> -c <C> --stage review`).

Elsewhere:

- After a mechanical conflict repair on a shipped pull request, on a lane with a review stage, the pull request is left unarmed for a re-review. That covers a small-tier pull request and a large-tier one whose approval still covers the repair merge; under the blocking loop both were re-armed. After a changelog repair a small-tier pull request is left unarmed unless the repair's tree proof holds, where under the blocking loop it was re-armed.
- Standalone `/prep-pr` runs its self-review until a clean round, capped by `review.max_cycles` (8) in place of 3, and checks the tip before it ships.

A client already on `clean` with `review.confirm_backend` unset will notice two things. The other-vendor confirm round it gets today stops until it sets the key. And a commit made after its last clean round is reviewed by the loop vendor in the review stage, where today the confirm vendor reviews a conflict resolution or an autofix from inside finalize. On a codex lane that review reads the whole diff, where today's round read the resolution or the autofix alone.

This list was built by reading every source file that reads the mode and every stage-document passage marked clean-mode only. Three review passes each found items an earlier draft had missed, so B1 checks it again against the code it changes.

One known gap in the clean loop would become everyone's: a row regressed to impl from a `review_not_converging` stop carries no findings to the IMPL run (#4278). B1 does not land until that is fixed.

No second vendor, no confirm round and no setting is added to the default path. The changes in the list above are added. That decision is the maintainer's, recorded here and in the ADR that ticket S1 writes.

## Design

The work is in two halves. Epic I makes the clean loop simpler and able to stand in for every case the blocking loop serves. Epic II removes the blocking loop once nothing needs it. No ticket in Epic I changes anything for a client still on `blocking`.

One principle shapes both halves. A workflow rule is stated once: in the stage document a session follows, or in the layer every lane shares (the ledger and dispatch). The tip rule is a stage transition, so it belongs to dispatch. Today its consequence is written twice, as prose in `auto-dev-finalize.md` Step 4.0b and as Python in `stage_verification/finalize_gates.py`, and each copy chooses between the special round and the park. After this RFC both copies report the tip and dispatch decides what happens next.

### Epic I — The clean loop covers every review

Seven changes, in two groups. The first three make a commit after review an ordinary thing the loop handles. The last four close the cases only the blocking loop serves today.

Moved tip. When finalize reports a tip that is past the last clean round, or a ledger with no clean round, dispatch returns the row to the review stage by itself. The review session derives its basis as any round does. The return is counted against the cap dispatch already applies to its finalize-to-impl return (two per row); at the cap the row parks as it does today, with today's release command. Two cases still park at once, as today: a row that carries `scope_hint: large`, whose release is the operator's, and a tip check whose fetch failed, which is released back to finalize. A lane with no review stage is never returned to one.

Large tier. The stale-tip park's release is operator-only today only for a row that carries `scope_hint: large`; a row that is large by its computed tier is released by an agent. A5 keeps that line: the computed-large row returns by itself, and after its round it parks for the large-tier approval, as every large review does. The return clears the recorded approval, as every regress does, because the approved commit is no longer the tip. Finalize Step 4.0 runs before Step 4.0b and is unchanged: a large row that gained a non-merge commit after its approval parks there for its operator, as it does today under both loops, and A5's rule never sees it. Only a large row that passes Step 4.0 reaches the tip check and is returned: one whose move is a merge of the default branch, one with no clean round, or one whose head is not pushed.

Housekeeping the return needs. The shared regress stamps a marker that pages when a return from finalize to impl made no progress; a moved-tip return leaves the branch head where it was by design, so it must not arm that page. And a pull request left armed for auto-merge by an earlier finalize run must not be able to merge the unreviewed tip while the row is back in review.

Merges. After a merge of the default branch the review diff base moves, so the basis reports `base_changed` and the next round is a full read. `assess_resolution_round` already computes the one thing nobody has reviewed in such a merge, the difference between the tree git would write and the tree the merge commit has. This epic makes that difference the basis of an ordinary loop round on a `claude-native` lane. It no longer needs a confirm backend and no longer runs from inside finalize. The basis has no shape for it today: every delta is the diff from the prior round's head to the current head, which after a merge holds everything the merge brought in. So A6 adds a basis shape that names the two trees and the files, takes precedence over `base_changed`, and is understood by the roster, the stage document and `record-round`. The codex lane's basis is a record of what its pass read and does not steer the pass, and the opencode loop reads the whole diff, so on those lanes the round after a merge is a full read. A repository review engine round is a full read after a merge too, as it is today.

Special rounds. With those two in place, the `delta-confirm` round and the autofix proof have no caller: a resolution is reviewed by the next loop round, and an autofix commit is a plain commit whose diff the next loop round reads. Both are deleted. On a codex lane with a confirm round this costs a full read where the special round read the resolution or the autofix alone; the changelog names it, and A7's hardening can reverse it if measurement says so. The changelog repair carry is kept; whether it is still worth its proof is left to that ticket's hardening.

Confirm. `review.confirm_backend`, when unset, resolves to the other vendor. This epic makes unset mean `none`. A client that wants the second, independent read sets `confirm_backend` to the vendor its loop is not on, as today. A value in the loop's own family still runs no round (`has_independent_confirm`), which the stage docs do not say yet (#4281). After the two changes above, an independent confirm backend gates the confirm round and nothing else. This rewords RFC 0022 D-R1 ("two full reads, bounded") to one full read plus delta rounds, with the second read by choice.

Rowless runs. An interactive `/auto-dev-review`, a `/guided-issue` review phase and a bare headless spawn have no dev-queue row, and the clean loop refuses them. `/prep-pr` solved this for itself with `cw review converge init --no-confirm` and a ledger keyed by branch. This epic lifts that from a `/prep-pr`-only path to the rule for any run with no row. Such a run never runs a confirm round, whatever the client configures, because the confirm round reads the row. It has no dispatch either, so when its tip moves the run itself goes round again, as `/prep-pr` does.

No review stage. A lane whose pipeline has no review stage never writes a ledger, so finalize Step 4.0b parks its rows. That lane shape is the user's choice, and under the blocking default it ships. The tip check applies only where a review stage exists, in finalize and in the review-recipe repair fence, which runs the same check.

Override. The override is reachable only from the `codex_must_fix_findings` and `review_confirm_must_fix` parks, under either loop. A `claude-native` review stop and a `review_not_converging` stop have no override today, and this RFC adds none. On a clean client the override needs a ledger whose last round it can converge, and its refusal names `blocking` as the way out. This epic records the dirty round on the default codex lane, lets the override converge a ledger whose last round is a dirty loop round when no confirm round applies, and removes that wording. A never-deferrable MUST_FIX is refused on that round, as it is today on a dirty confirm round.

### Epic II — Remove the blocking loop

Two steps, kept apart on purpose. The first is small and changes behavior: the `convergence` field goes, every reader sees the clean loop, and a config or context written by an older cw still loads. The second is large and mechanical: the dead blocking branches come out of the remaining modules and their tests. Splitting them keeps the risky change in a small diff and the big diff free of behavior.

Version skew decides one detail. A worker loads its stage docs from its own worktree and runs the installed `cw`, and the two can differ by a release. A stage doc from before this RFC reads `convergence` from `cw review converge config` and treats a missing value as `blocking`. So `converge config` keeps printing `"convergence": "clean"` as a constant. An old doc then takes its clean path, which exists, and a new doc ignores the field. The other direction has no code fix: a stage doc from after this RFC on a cw from before B1 calls `converge init`, gets a no-op and has no ledger to record a round in. So the rewritten docs (B3) are dispatched only once a release that contains B1 is installed.

The stage docs and skills then drop every "if blocking / if clean" passage, the sparse-feedback skip, the fork-point diff base and the five-cycle `review_blocked` exit. The reviewer roster rules and the reviewer prompt contract are not touched.

### What this RFC does not change

Each harness keeps the review implementation it has. A `claude-native` session follows the stage document. The codex lane's review stays driven by cw's Python (RFC 0018 D-2), with its own fix-cycle cap. The opencode loop keeps its hand-written prompt and full rounds. The contract manifest (`src/cw/data/contract_manifest.yaml`) shows how far apart the three are on review: of 87 review rules the codex lane carries 15 and the opencode lane 8. Closing that distance, so that one review skill runs on every harness as RFC 0025 did for the repository's own review engine, is a separate decision and a separate RFC. (Amended 2027-01-02, [ADR-0030](../adr/0030-one-skill-per-stage.md). This describes the starting point. Migrated stages share one skill.)

## Phasing

| Wave | Record | Epic I | Epic II |
|------|--------|--------|---------|
| 0 (seam) | S1 — ADR and RFC amendments | | |
| 1 | | A3 · A5 · A6 | |
| 2 | | A2 · A7, then A1 · A4 | |
| 3 | | | B1 — behavior switch |
| 4 | | | B2 · B3 · B4 |

## Resolved decisions

Firm leans, decided to unblock sprint breakout. Each is reversible at ticket-hardening if the code contradicts it.

- **D-1 — One review loop.** The clean convergence loop is the only review loop: one full round, then delta rounds until a round is clean. `review.convergence` is removed and the blocking loop is deleted, not kept as an opt-out. Each harness keeps its own implementation of the loop (D-17). (Amended 2027-01-02, [ADR-0030](../adr/0030-one-skill-per-stage.md). The separate implementation exception ends at migration. Loop policy stands.)
- **D-2 — Rowless runs use the same loop.** A run with no dev-queue row (interactive, guided, bare headless) runs the clean loop on a ledger keyed by branch, as `/prep-pr` does, and is never refused for lacking a row. `/guided-issue` keeps its own stops and fix cap.
- **D-3 — A rowless run has no confirm round.** Whatever `review.confirm_backend` says, a run with no row runs none, and its ledger records that.
- **D-4 — Confirm is opt-in and gates only the confirm round.** An unset `review.confirm_backend` resolves to `none` on every loop backend. `codex` and `claude` keep their meaning. No install needs a second vendor to review, and no other round depends on having one. A client already on `clean` with the key unset loses the confirm round it gets today, and the changelog names that group and the value that restores the round. This amends RFC 0017 D-9 and RFC 0018 D-3, which assume the round runs when the key is unset.
- **D-5 — No review stage, no tip check.** A lane whose pipeline has no review stage passes finalize Step 4.0b and the review-recipe repair fence without a ledger, and is never returned to a review stage it does not have. The large-ticket approval park on such lanes (#2779) is unchanged.
- **D-6 — The retired key is stripped with a warning.** A `clients.yaml` that still carries `review.convergence`, with either value, loads; the key is dropped with one warning per process. Precedent: the retired `default_merge_delta_confirm` key. A load error would stop every client on upgrade.
- **D-7 — `converge config` keeps reporting `convergence: clean`.** The field stays in the command's JSON as a constant so a stage doc from before this RFC takes its clean path. Removing the field is out of scope.
- **D-8 — Rows in flight get one review.** A row reviewed by the blocking loop and finalized after upgrade has no ledger. Finalize reports `no_clean_round` and dispatch returns the row to review (D-12), with no operator step unless the row is large tier: a row that carries `scope_hint: large` parks for its operator and is not returned, and a row that is large by its computed tier waits for its approval after the round. A row parked `codex_must_fix_findings` before upgrade has no ledger either, and the override refuses it until one requeue to review has run. No migration writes a ledger for either.
- **D-9 — Behavior first, deletion second.** The behavior switch (B1) and the removal of dead branches (B2) are separate tickets, in that order.
- **D-10 — Each lane keeps its own cap.** On a `claude-native` lane the fix-cycle cap is `review.max_cycles` (default 8) and a loop that stops improving ends as `review_not_converging`; the five-cycle `review_blocked` exit and the sparse-feedback skip are removed. The codex fix loop keeps its cap of 5 cycles per run. The `claude-native` rule applies to standalone `/prep-pr`.
- **D-11 — Ships as a breaking change in a normal release.** A `feat!` commit and a changelog entry that names what a default user will notice. It does not wait for 2.0.
- **D-12 — A moved tip is another round, not a stop.** Finalize ships only a commit that a clean round reviewed, on every client. When finalize reports a stale tip on a lane with a review stage, dispatch returns the row to review by itself, counted against the cap of its existing finalize-to-impl return. At the cap the row parks as today. A row that carries `scope_hint: large` and a tip check whose fetch failed park as today. A row that is large by its computed tier and passes finalize Step 4.0 returns like any other and parks for its approval after the round; the return clears a recorded approval. A result that carries a Step 4.0 approval park is never returned. The return does not arm the regress-repeat page and does not leave a pull request able to merge the unreviewed tip. The rule lives in dispatch, once, for every harness.
- **D-13 — The override works without a confirm round, where it exists.** `cw dev-queue approve --override-must-fix` stays reachable from its two parks only. It converges a ledger whose last round is a dirty loop round when no confirm round applies, and the default codex lane records that round. Never-deferrable findings are refused, which is new for a client that was on the blocking loop, and no refusal names `blocking`.
- **D-14 — New stage docs need the new cw.** B3's docs are dispatched only after a release that contains B1 is installed, because a cw from before B1 writes no ledger for a default client.
- **D-15 — On a `claude-native` lane, a round after a default-branch merge reviews the resolution only.** When everything since the prior round is merges of the default branch and exactly one carries a resolution or a hand edit, the next built-in loop round's basis is that resolution's diff. Merges git itself would write need no round (ADR-0022), unless the client set `review.default_merge_tolerance: false`. Any other shape falls back to the basis rules as they stand, with a typed reason. A repository review engine round, and any round on a codex or opencode lane, is a full read after a merge.
- **D-16 — The special rounds are deleted.** `cw review converge delta-confirm` and the autofix proof are removed once D-12 and D-15 are in place. An autofix commit is a plain commit; the next loop round reads its diff on a `claude-native` lane and the whole diff on a codex or opencode lane. The changelog repair carry (#2921, #3375) is kept.
- **D-17 — One rule, one place; harness implementations stand.** A rule this RFC adds or changes is stated in the stage document or in the shared ledger and dispatch layer, not once per harness. The codex lane's Python-driven review (RFC 0018 D-2) and the opencode loop's full rounds (RFC 0022 D-R6) are unchanged. (Amended 2027-01-02, [ADR-0030](../adr/0030-one-skill-per-stage.md). For migrated stages only, a shared skill supersedes the harness implementation exception. Confirmation, tip handling and convergence follow the policy shipped at cutover.)
- **D-18 — Default-branch merge tolerance applies to every client.** ADR-0022's rule, which today applies in clean mode only, becomes the rule for all clients. `review.default_merge_tolerance: false` keeps the strict reading. The changelog names it.

## Tickets

### S1 — Record the decision: ADR and RFC amendments

- **Epic:** none
- **Wave:** 0
- **Sprint:** 1
- **Depends on:** none
- **Context:** Removing a default changes what every user gets without choosing it, and the project rule on operating choices asks for the decision behind such a change to be named. RFC 0022 D-R1 says a ticket gets two full reads, and ADR-0022 describes the `delta-confirm` round; both are reworded by this RFC. The guided run's statement that its review is blocking is in the `guided-issue` skill, not in RFC 0026, and A1 and B3 change it there.
- **Scope:** D-1, D-2, D-4, D-11, D-12, D-16, D-18
- **Acceptance:**
  - A new ADR states that cw has one review loop, that the independent confirm round is opt-in, that a moved tip returns the row to review by itself and when it parks instead, who decided it, and what each group named under Motivation will notice.
  - `docs/adr/README.md` lists the ADR.
  - RFC 0022 carries a dated amendment that replaces D-R1 with one full read plus delta rounds and the second read by choice, and leaves #4130 open.
  - RFC 0017 D-9 and RFC 0018 D-3 each carry a dated amendment saying the confirm round runs only for a client that set `review.confirm_backend`.
  - ADR-0022 carries a dated amendment saying a conflict resolution is reviewed by the next loop round and that its merge tolerance applies to every client.
  - No source file, stage doc or skill changes in this ticket.

### A3 — A lane with no review stage passes the finalize tip check

- **Epic:** I
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** S1
- **Context:** Finalize Step 4.0b requires a converged ledger in clean mode, and a lane with stages such as plan, impl, finalize never writes one, so `cw doctor` warns that its rows will park. The review-recipe repair fence (`src/cw/reconcile/review_recipes/repair_fence.py`) runs the same ledger check for a clean client. Under the blocking default that lane ships and its repair recipes run.
- **Scope:** D-5
- **Acceptance:**
  - A row on a lane whose resolved pipeline has no review stage reaches finalize and is not parked `review_tip_check: stale (no_clean_round)`.
  - A row on a lane that has a review stage and no converged ledger still gets the stale-tip result.
  - The large-ticket park on a lane with no review stage (#2779) is unchanged.
  - `cw doctor` no longer warns for a clean client's lane that has no review stage.
  - The changelog and conflict repair recipes pass their tip check on such a lane without a ledger, and still refuse on a lane that has a review stage and no converged ledger.

### A5 — A moved tip returns the row to review by itself

- **Epic:** I
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** S1
- **Context:** Finalize Step 4.0b (`auto-dev-finalize.md`, and `_tip_check` in `src/cw/stage_verification/finalize_gates.py` for the codex lane) parks a stale tip as `review_pending_approval` stamped `stage4a_merge_gate`, with the friction token `review_tip_check: stale` and `next_actions: ["requeue_stage_review"]`. Dispatch never advances that park, so an operator or orchestrator runs the requeue. Dispatch already returns a blocked finalize row to impl by itself, capped at `FINALIZE_REGRESS_CAP` (sub-rule 5a of `_route_stage_failure`).
- **Scope:** D-8, D-12, D-17
- **Acceptance:**
  - A finalize result that carries the stale-tip token with reason `commits_after_clean_round`, `no_clean_round` or `head_not_origin_tip`, on a lane with a review stage, leaves the row pending at the review stage with no operator command, and a requeue event records the stage it left, the stage it entered and the reason.
  - The return counts against the same per-row cap as the finalize-to-impl return; at the cap the row parks with today's stale-tip park and today's release command.
  - A row that carries `scope_hint: large` parks as today and its release stays operator-only.
  - A row that is large by its computed tier and carries no `scope_hint` returns like any other row, its recorded review approval is cleared, and after its round it parks for the large-tier approval.
  - A large row that finalize Step 4.0 parks because its approval no longer covers the tip is unchanged by this ticket, and a result that carries a Step 4.0 approval park line is never returned, whatever else it carries.
  - The return does not stamp the marker that emits `finalize_regress_repeat`, or clears it, so a returned row whose branch head did not move raises no such page.
  - A pull request left armed for auto-merge by an earlier finalize run cannot merge the unreviewed tip while the row is in review; this ticket's hardening establishes whether that needs a disarm.
  - A result with reason `tip_check_fetch_failed` parks as today and is released back to finalize.
  - A row on a lane with no review stage is never returned to review.
  - The rule is one function in dispatch; a test drives it with a `claude-native` finalize result and a codex finalize result and both rows return.
  - The returned review session reviews the change since the prior round when `cw review converge basis` says delta, and the whole diff with the recorded reason when it does not.
  - A client on `review.convergence: blocking` is unchanged by this ticket.
  - `auto-dev-finalize.md` Step 4.0b, `docs/dispatch-runbook.md` and the `cw-orchestration` state map say the row returns by itself and name the three cases that park.

### A6 — A round after a default-branch merge reviews the resolution only

- **Epic:** I
- **Wave:** 1
- **Sprint:** 1
- **Depends on:** S1
- **Context:** After a merge of the default branch the review diff base moves (`verify_diff_base` treats a pin from before the merge as stale), so `cw review converge basis` reports `base_changed` and the next round reads the whole diff. `assess_resolution_round` already computes the unreviewed part of such a merge, the difference between the tree `git merge-tree --write-tree` writes and the merge commit's tree, but only for `delta-confirm`, only when the ledger has an independent confirm backend, and only from inside finalize. The basis model (`EngineRoundBasis`) has no shape for a tree-to-tree diff: every delta consumer diffs the prior round's head against the current head.
- **Scope:** D-15, D-17
- **Acceptance:**
  - The basis gains a shape for a resolution: the two trees and the files the resolution changed. `cw review converge basis` reports it for a head that is past the prior round's head only by merges of the default branch, exactly one of which carries a resolution or a hand edit, and it takes precedence over `base_changed`.
  - On a `claude-native` lane the roster, the review stage document and `record-round`'s basis verification accept that shape, and the reviewers read the resolution's diff and not the diff from the prior head.
  - When every merge in that span is one git itself would write, no round is needed and the tip is accepted, as today, unless the client set `review.default_merge_tolerance: false`.
  - More than one resolution, a merge of any other branch, a conflict marker left in the resolved tree or unreadable git state gives a full round with a typed reason.
  - The round runs on the loop backend and is recorded as a loop round with that basis; it needs no confirm backend.
  - A repository review engine round and the codex and opencode lanes are unchanged: after such a merge they read the whole diff.
  - A client on `review.convergence: blocking` is unchanged by this ticket.

### A2 — The confirm round is opt-in

- **Epic:** I
- **Wave:** 2
- **Sprint:** 1
- **Depends on:** A5, A6
- **Context:** `resolve_confirm_backend` turns an unset `review.confirm_backend` into the vendor the loop is not on, so a clean client with one vendor parks every ticket `confirm_backend_unavailable`. The blocking loop has no confirm round, so the default user has none today. This ticket follows A5 and A6 so that a client with no confirm backend never loses the review of a post-review commit.
- **Scope:** D-4
- **Acceptance:**
  - An unset `review.confirm_backend` resolves to `none` for a `claude-native`, `codex` and `opencode` loop, and the ledger converges on the loop alone.
  - An explicit `codex`, `claude` or `none` behaves as before this ticket.
  - `cw review converge config` and `cw doctor`'s `review-convergence` check report the resolved value, and doctor no longer tells a lane with the key unset that it needs a second vendor.
  - The review history and the PR sign-off say that no confirm round ran and do not call the default an opt-out.
  - `config/CONFIG_REFERENCE.md` and `docs/INSTALL.md` say that reviewing needs no second vendor and how to turn the confirm round on.
  - The confirm step in `auto-dev-review.md` and its appendix no longer name `codex` as the default, and say that a confirm backend in the loop's own family runs no round (#4281).
  - A test pins the arguments and ledger for the key omitted and for each explicit value.
  - The changelog entry names clients already on `clean` with the key unset, says their confirm round stops, says a commit after their last clean round is reviewed by the loop vendor, and gives the value that restores the confirm round.

### A7 — Delete the delta-confirm round and the autofix proof

- **Epic:** I
- **Wave:** 2
- **Sprint:** 1
- **Depends on:** A5, A6
- **Context:** `cw review converge delta-confirm` (`src/cw/cli/review/converge_delta.py`), its finalize caller (`src/cw/stage_verification/finalize_delta_confirm.py`) and the autofix proof (`src/cw/autofix_only.py`) review a post-review commit from inside finalize, on the confirm backend, and refuse a ledger with no independent confirm. After A5 and A6 the review stage reviews the same commits on the loop backend, so these are a second route to one review.
- **Scope:** D-16, D-17
- **Acceptance:**
  - `cw review converge verify-tip` no longer prints `delta_confirm_eligible`, `resolution_files` or `autofix_files`, so a stage doc from before this ticket never calls the removed command.
  - `cw review converge delta-confirm`, `finalize_delta_confirm.py` and `autofix_only.py` are removed, with the confirmation-job route that launched the round.
  - `has_independent_confirm` has no reader outside the convergence engine.
  - `auto-dev-finalize.md` Step 4.0b and the codex `_tip_check` have no conflict-resolution branch: they report the tip and nothing else.
  - A row whose only commit after the clean round is a declared autofix returns to review, and on a `claude-native` lane the next round reads that commit's diff and not the whole branch.
  - On a codex or opencode lane a row returned to review reads the whole diff, and the changelog says that a codex lane with a confirm round loses the resolution-only and autofix-only rounds.
  - The changelog repair carry (`clean_sha_remaps`) behaves as before this ticket.
  - The contract manifest drops the elements of the removed stage-doc blocks and its drift test passes.
  - `docs/dispatch-runbook.md` describes one behavior for a commit after the clean round.
  - Coverage floors and the patch-coverage gate pass without lowering a floor.

### A1 — Rowless runs use the clean loop

- **Epic:** I
- **Wave:** 2
- **Sprint:** 1
- **Depends on:** A2
- **Context:** `cw review converge config` returns `dispatch_refusal` for a clean client with no ticket id, so interactive `/auto-dev-review`, the `/guided-issue` review phase and a bare headless spawn only work in blocking mode. `/prep-pr` already runs the clean loop with `--no-confirm` on `.cw/prep-pr-convergence.json`, and `converge init` rejects `--no-confirm` on any other ledger. `converge init` is a no-op for a client that is not on `clean`, so this ticket's behavior is observable on a clean client only until B1.
- **Scope:** D-2, D-3, D-12
- **Acceptance:**
  - An interactive `/auto-dev-review` on a clean client with no dev-queue row runs the clean loop on a ledger keyed by branch and is not refused.
  - A headless run with no ticket id on a clean client does the same and no longer exits `agent_block` with the dispatch message.
  - On a clean client the `/guided-issue` review phase uses that loop; its stops, its fix cap and its wording to the user about what was reviewed stay correct.
  - A rowless run records no confirm round whatever `review.confirm_backend` is set to.
  - A headless run with no ticket id passes finalize Step 4.0b against the ledger its review wrote.
  - A rowless run whose tip moved after its clean round runs another round itself before it ships, as `/prep-pr` does.
  - After a fix cycle a rowless run reviews the change since the prior round when the basis is trusted, and falls back to a full round with a recorded reason when it is not.
  - `/prep-pr` behaves as before this ticket.
  - A dispatched row's review is unchanged by this ticket.

### A4 — The override works without a confirm round

- **Epic:** I
- **Wave:** 2
- **Sprint:** 1
- **Depends on:** A2
- **Context:** The override is reachable only from the `codex_must_fix_findings` and `review_confirm_must_fix` parks (`_OVERRIDABLE_PARKS` in `src/cw/dev_queue/must_fix_override.py`). On a clean client `_check_ledger_when_clean` refuses it unless the ledger is converged at the verdict's commit or its last round is a dirty confirm round, and the refusal tells the operator to switch the client to `review.convergence: blocking`. The default codex lane has the fix loop off: its driver returns on a first-review MUST_FIX before any round is recorded, so there is no ledger for the override to converge. A client on the blocking loop skips the ledger check altogether, so its override needs no ledger and refuses no never-deferrable finding.
- **Scope:** D-13
- **Acceptance:**
  - A codex review with the fix loop off that parks `codex_must_fix_findings` on its first review records that review as a dirty loop round on the ledger.
  - On a client with no confirm round, `cw dev-queue approve <T> --override-must-fix --reason "<why>"` on a `codex_must_fix_findings` park whose ledger's last round is a dirty loop round converges the ledger at the verdict's reviewed commit, and a requeue to finalize passes the tip check.
  - On the `codex_must_fix_findings` park a verdict that carries a never-deferrable `coverage.*` or `acceptance.*` MUST_FIX is refused on a dirty loop round, as it is today on that park's dirty confirm round. The `review_confirm_must_fix` park's refusal, which also covers a never-deferrable SHOULD_FIX, is unchanged.
  - A `codex_must_fix_findings` park with no ledger is refused with a message that names the one requeue to review that gives it one.
  - On a client with a confirm round the override behaves as before this ticket.
  - A `review_not_converging` stop and a `claude-native` review stop have no override, as before this ticket.
  - No refusal message tells the operator to switch to `review.convergence: blocking`.
  - A test covers the codex lane with the fix loop on and with it off.

### B1 — Clean is the only value: remove `review.convergence`

- **Epic:** II
- **Wave:** 3
- **Sprint:** 2
- **Depends on:** A1, A2, A3, A4, A5, A6, A7
- **Context:** `ReviewConfig.convergence` defaults to `blocking` and is stamped into `.claude/cw-context.json`, where `cw review converge config` reads it. Stage docs written before this RFC branch on that command's `convergence` field and read a missing value as `blocking`. Twenty-two source files read the mode; References lists the ones whose behavior a default user can observe.
- **Scope:** D-1, D-6, D-7, D-8, D-9, D-10, D-11, D-12, D-18
- **Acceptance:**
  - `ReviewConfig` has no `convergence` field, and `review.engine` no longer checks it.
  - A `clients.yaml` that carries `review.convergence` with either value loads; the key is dropped with one warning per process that names the key and says there is one review loop.
  - A cw context written by an older cw that says `blocking` is read as the one loop, and the context schema version is bumped.
  - `cw review converge config` prints `"convergence": "clean"` for every context.
  - A dispatched review on a `claude-native`, `codex` and `opencode` lane runs the clean loop for a client that never set the key.
  - A row with no ledger that reaches finalize and does not carry `scope_hint: large` is returned to review by dispatch; unless it is large by its computed tier it converges with no operator command; a test covers it.
  - A row regressed to impl from a `review_not_converging` stop delivers the ledger's open findings to the IMPL run on the `claude-native` and codex lanes; #4278 is fixed before this ticket merges or by it.
  - The `cw review converge suppress` example every review now follows passes the `{"verdict": ...}` payload the command requires (#3923).
  - The changelog entry is marked breaking and lists every item under "What a user who never set `review.convergence` will notice" in RFC 0029's Motivation.
  - For each of those items a test pins the behavior for a client with the key omitted.
  - The pull request maps every stage-document element whose text applies only in clean mode, and every mode reader it changes, to an item of that list or to "no observable change"; an item the list lacks is added to the changelog entry.
  - Standalone `/prep-pr` on a client that never set the key runs its self-review until a clean round, capped by `review.max_cycles`, and checks the tip before it ships.
  - Dead blocking branches may remain in modules this ticket does not need to touch; B2 removes them.

### B2 — Delete the blocking branches

- **Epic:** II
- **Wave:** 4
- **Sprint:** 2
- **Depends on:** B1
- **Context:** After B1 no reader can see a blocking mode, but about two dozen source files and 61 test files still carry branches, parameters and fixtures for it. This ticket is deletion only.
- **Scope:** D-1, D-9, D-10
- **Acceptance:**
  - No module under `src/cw` branches on a convergence mode: `is_clean` and its equivalents are gone, apart from the legacy-key strip and the constant `converge config` field.
  - The codex fix loop, the opencode review path, the must-fix override and the review recipes have one path each where they had two.
  - Tests that existed only to cover the blocking path are deleted, and tests parametrized over both modes cover the one loop.
  - No observable behavior changes: every command prints what it printed after B1 for the same inputs.
  - Coverage floors and the patch-coverage gate pass without lowering a floor.

### B3 — Stage docs and skills describe one loop

- **Epic:** II
- **Wave:** 4
- **Sprint:** 2
- **Depends on:** B1
- **Context:** `auto-dev-review.md`, `auto-dev-finalize.md`, `auto-dev.md`, `prep-pr.md`, the review appendix and the `cw-orchestration`, `guided-issue`, `orchestrate-sprint` and `cw-queue-peek` skills each describe both loops. The stage docs are size-pinned and inventoried, and a worker loads them from its own worktree. A cw from before B1 writes no ledger for a default client, so these docs must not reach a worker until a release that contains B1 is installed.
- **Scope:** D-1, D-2, D-10, D-12, D-14
- **Acceptance:**
  - No stage doc or skill tracked under `.claude/` tells a session to branch on `blocking` or `clean`.
  - The sparse-feedback skip, the fork-point diff base passage and the five-cycle `review_blocked` exit are removed from the stage docs.
  - `guided-issue` no longer says its review is blocking, and the `cw-orchestration` state map has one entry for a review that hit its cap.
  - The reviewer roster rules and the reviewer prompt contract are unchanged.
  - Each changed stage doc is smaller than before, its size pin is lowered to the new size, and the stage-doc rule inventory is regenerated.
  - A dispatched review, an interactive review and a guided review each complete from the new docs against an installed cw that contains B1.
  - The stage docs say that an opencode loop round reads the whole diff and that a `claude-native` round after the first reads the change since the prior round.

### B4 — Contract and operator docs describe one loop

- **Epic:** II
- **Wave:** 4
- **Sprint:** 2
- **Depends on:** B1
- **Context:** `docs/headless-contract.md`, `config/CONFIG_REFERENCE.md`, `docs/INSTALL.md`, `docs/dispatch-runbook.md`, `docs/events.md` and ADR-0021 describe `review.convergence` and what each mode does.
- **Scope:** D-1, D-4, D-6, D-18
- **Acceptance:**
  - `config/CONFIG_REFERENCE.md` no longer documents `review.convergence` as a setting, says the key is retired and stripped, and says `review.default_merge_tolerance` applies to every client.
  - `docs/headless-contract.md` describes one review loop and its exits.
  - `docs/dispatch-runbook.md` has one procedure for each review park where it had one per mode.
  - `docs/INSTALL.md` and `docs/events.md` carry no blocking-mode text.
  - ADR-0021 says the confirm round it covers runs only for a client that opted in.
  - The opencode section of `docs/dispatch-runbook.md` says the confirm round is opt-in and that each loop round reads the whole diff.

## References

- `src/cw/models/client.py:501` — `convergence: Literal["blocking", "clean"] = "blocking"`, the default this RFC removes; `:559` the engine validator that reads it; `:569` `is_clean`; `:582` `to_context`, which stamps it; `:504` `default_merge_tolerance`, on by default and read in clean mode only.
- `src/cw/context_schema.py:175` — `CW_CONTEXT_SCHEMA_VERSION = 29`, bumped by B1.
- `src/cw/review_convergence/_tip.py:58` — `evaluate_tip`, the one rule; `:43` `has_independent_confirm`, read by the engine (`_engine.py:232`, `:587`), by `_resolution.py:194` and by `autofix_only.py:168`.
- `src/cw/stage_verification/finalize_gates.py:405` — `_tip_check`, the codex lane's copy of Step 4.0b; `src/cw/stage_verification/finalize_result.py:312` — the park it builds.
- `.claude/commands/auto-dev-finalize.md:189` — Step 4.0b, the `claude-native` copy, with its conflict-resolution round.
- `src/cw/dev_queue/gates.py:171` — `is_finalize_park`; `:192` `stale_tip_reason`; `src/cw/dev_queue/finalize_park.py:122` — `is_stale_tip_park`, what A5's rule keys on.
- `src/cw/dispatch/routing/stage_failure.py:459` — `_route_stage_failure`; `:524` its sub-rule 5a, the existing automatic return from finalize to impl; `src/cw/auto_dev_result/schema/_vocab.py:477` — `FINALIZE_REGRESS_CAP = 2`; `src/cw/dev_queue/lifecycle.py:749` — `_stage_regress`, the shared regress; `:832` the marker it stamps on a return from finalize; `:857` it clears the recorded review approval; `src/cw/dispatch/regress_repeat.py:90` — the page that marker arms.
- `src/cw/review_convergence/_basis.py:139` — `_base_changed`, why a round after a default merge is a full read today; `src/cw/review_convergence/_diff_base.py:190` — `verify_diff_base`.
- `src/cw/review_convergence/_resolution.py:218` — `assess_resolution_round`, the resolution diff A6 moves into the basis.
- `src/cw/cli/review/converge_delta.py:287` — the `delta-confirm` command; `src/cw/stage_verification/finalize_delta_confirm.py:139` — `confirm_resolution`; `src/cw/autofix_only.py` — the autofix proof. A7 deletes all three.
- `src/cw/codex_round_basis.py:7` — the codex basis records what a pass read and does not steer it; `:59` a re-entered codex loop reads the whole diff (`loop_reentry`), the subject of #4130; `src/cw/codex_fix_loop/review_pass.py:81` — the codex fix loop's re-review reads the change since its last cycle under either loop.
- `src/cw/models/engine_round.py:48` — `EngineRoundBasis`, with no shape for a tree-to-tree diff; `src/cw/cli/review/converge_roster.py:117` — a delta consumer that diffs the prior head against the current head.
- `src/cw/review_approval.py:146` — a row is large tier by `scope_hint` or by its computed tier; `src/cw/dev_queue/next_commands/parked.py:268` — the stale-tip release is agent-runnable unless the row is human-kept.
- `src/cw/codex_loop_rounds.py:221` and `src/cw/opencode_clean_review.py:325` — `review_not_converging` on the codex and opencode lanes.
- `src/cw/reconcile/review_recipes/changelog_repair.py:281` — the only writer of a clean-commit remap; a mechanical repair has none.
- `src/cw/cli/review/converge.py:123` — `DISPATCH_REFUSAL`, the rowless refusal A1 removes; `:241` `dispatch_refusal`; `:121` `_PREP_PR_LEDGER_RELATIVE_PATH`; `:437` `--no-confirm`, valid only with the `/prep-pr` ledger; `:308` `load_convergence_config`, which reads the stamped context; `:488` `converge init` is a no-op when the context is not clean, the reason for D-14.
- `src/cw/review_convergence/_backend.py:45` — `resolve_confirm_backend`, where unset becomes the other vendor (A2).
- `src/cw/review_convergence/_store.py:38` — the ledger at `<worktree>/.cw/review-convergence.json`.
- `src/cw/dev_queue/must_fix_override.py:359` — `_OVERRIDABLE_PARKS`; `:533` `_check_ledger_when_clean`; `:629` `_override_plan`, which accepts only a dirty confirm round; `:552` the early return for a client not on `clean`; `:642` the codex park's refusal of a never-deferrable MUST_FIX; `:681` `_never_deferrable`, which the confirm park uses and which covers MUST_FIX and SHOULD_FIX.
- `src/cw/codex_fix_loop/_driver.py:174` — `_MAX_FIX_CYCLES = 5`; `:680` the return before any round is recorded when the fix loop is off; `src/cw/codex_clean_confirm.py:888` — `apply_clean_confirm` returns on a blocked result; `src/cw/models/orchestrator_config/orchestrator.py:326` — the fix loop is off by default.
- `src/cw/review_convergence/_merge_tolerance.py:158`, `:531` — merge tolerance read in clean mode only (D-18).
- `src/cw/codex_background.py:387` — the unpushed clean exit is refused with the fix loop on or in clean mode.
- `src/cw/dev_queue/review_attestation.py:379` — no attestation when the ledger is absent or disagrees, in clean mode.
- `src/cw/review_workspace/_continuity.py:222` — "clean review requires a ledger"; B1 accounts for it.
- `src/cw/reconcile/review_recipes/repair_fence.py:155` — `clean_mode` on the fence snapshot; `:203` `_check_tip`, the second tip check A3 covers.
- `src/cw/opencode_clean_review.py:128` — the opencode loop round reviews the entire diff.
- `src/cw/doctor/review_convergence.py:1` — the per-lane check that warns on a lane with no review stage and on a missing second vendor.
- `src/cw/executor/_capabilities.py:39` — all three harnesses declare `clean_mode_review`.
- `src/cw/data/contract_manifest.yaml` — the per-harness disposition of every stage-doc rule; `finalize.conflict-resolution-round` is the element A7 removes.
- `.claude/commands/auto-dev-review.md:31` — the clean-mode run-start guard; `:60` the clean-mode head; `:654` the sparse-feedback gate; `:703` the confirm step.
- `.claude/commands/auto-dev-review.md:797` — the review-history comment posted on every clean-mode exit; `:751` the one posted on a `review_not_converging` stop. `.claude/commands/auto-dev-finalize.md:1176` — review-debt filing for deferrals the codex and opencode lanes recorded; `:139` Step 4.0's approval rule for a large row.
- `.claude/commands/prep-pr.md:396` — the rowless clean loop `/prep-pr` already runs.
- `.claude/commands/ship-it.md:184` — Step 3a, which can commit a changelog entry at finalize.
- `.claude/skills/guided-issue/SKILL.md:420` — "Review is blocking here, whatever `cw review converge config` prints".
- `docs/dispatch-runbook.md:2696` — the tip rule and its release by a requeue to review, which runs a normal round.
- `docs/rfcs/0022-worker-context-cost.md:83` — D-R1, two full reads; `:262` R2, delta rounds specified for clean mode only.
- `docs/rfcs/0017-repo-review-engine.md:53` — D-9, the confirm round still runs after an engine pass; `docs/rfcs/0018-backend-stage-parity.md:64` — D-2, codex REVIEW stays Python-driven; `:65` — D-3, the confirm round is unchanged. S1 amends D-9 and D-3.
- `docs/adr/0022-a-clean-default-branch-merge-never-causes-a-review.md` — the tip rule and `delta-confirm`; S1 amends it.
- `docs/adr/0021-claude-confirm-spend-is-uncapped-by-decision.md` — confirm spend has no cap.
- `config/CONFIG_REFERENCE.md:75` — the `review` row; `:1180` the all-codex lane's confirm prerequisite.
- `tests/test_stage_doc_size_pins.py:273` — the stage-doc size pins B3 lowers.

## Handoff Brief

**Authored:** 2026-12-30 at 464ae698
**Exit:** 1 sprint block

### Decisions

D-1 to D-18 under "Resolved decisions" above are the decisions; they are not repeated here. Rationale for the ones the maintainer made in dialogue:

- **D-1, D-2 — one loop, rowless included.** Chosen over keeping the old loop for interactive and guided runs because that keeps both loops in the stage docs. Reverses at: never, short of a new RFC.
- **D-4 — confirm opt-in.** Chosen because it is the only default under which removing the blocking loop asks no user for a second vendor or a second full read. It holds only because D-12, D-15 and D-16 leave the confirm backend gating nothing but the confirm round. Reverses at: a new RFC, with a measured confirm-round catch rate.
- **D-12, D-16 — a moved tip is another round, and the special rounds go.** The maintainer's question was why a commit after review needs proofs, a second vendor or an operator at all, when the loop can read the change. Chosen over keeping the park (an operator step in the default path) and over running the special rounds on the loop backend from inside finalize (a second place where review runs). Reverses at: A5's hardening, if a returned review plus a second finalize session costs more than the rounds it replaces; #4676 measures it.
- **D-17 — one rule, one place.** The maintainer's model is that a workflow step is a skill cw delivers to a session, and that stages are separate from harnesses. This RFC applies it to the rules it touches and leaves the harness implementations alone. Reverses at: the RFC that takes up review on every harness. (Amended 2027-01-02, [ADR-0030](../adr/0030-one-skill-per-stage.md). For migrated stages only, a shared skill supersedes the harness implementation exception. Confirmation, tip handling and convergence follow the policy shipped at cutover.)
- **D-13, D-14.** Both close a hole an earlier draft left: an operator with no way to override on the default codex lane, and new stage docs on an old cw. Reverses at: ticket-hardening, if the code contradicts them.

### Rejected approaches

- **Flip the default, keep `blocking` as an opt-out** — carries both loops for good.
- **Remove blocking for dispatched rows only** — interactive and guided keep the old loop under another name, so most of the stage-doc text survives.
- **Rowless runs must enqueue to be reviewed** — the guided run (RFC 0026, the `guided-issue` skill) walks one issue through with a person and has no dev-queue row.
- **Confirm defaults to the other vendor** — a new prerequisite and a new round for every user who never chose them.
- **Confirm default follows the client's lanes** — a resolver that reads lane config and a default that differs per client; and a same-vendor confirm runs no round today, so the fallback half of it would be new behavior.
- **Teach the blocking loop to do delta rounds** — a second implementation of the same thing.
- **Reject a config that still carries the key** — stops every client loading on upgrade.
- **Keep the blocking loop's tip tolerance when there is no confirm round** — two tip rules, so half of the second loop survives in finalize.
- **Confirm opt-in with the stale-tip park left as it is** — every default user gets an operator step after any post-review commit. This was the first filed shape of this RFC and review of it is what showed the cost.
- **Run the resolution and autofix rounds on the loop backend from inside finalize** — keeps both proofs and a second place where review runs.
- **Move the codex and opencode review onto the stage document here** — reverses RFC 0018 D-2 and is larger than everything else in this RFC.

### Evidence

- 728 of 728 Claude-lane review sessions in nine days read `convergence: blocking` from their context; `cw review converge basis` and `converge roster` were called zero times.
- The diff a reviewer read matched the size of the merged PR patch, so the diff base is right and the cost is rounds times roster times diff, not a wrong base.
- At a fixed diff size and effort level, cost per reviewer run was flat across nine releases.
- One clean-mode review had recorded a round locally when this was written, a full round 1. No delta round and no clean-mode finalize had been seen yet.
- Three recently merged pull requests in this repository carried their changelog entry in the implementation commits, with no separate changelog commit at finalize. Three is a sample, not a rate.
- The contract manifest lists 349 stage-doc rules: `claude-native` implements all of them, the codex lane 148 (every one by code reference), the opencode lane 30. For the review stage the figures are 87, 15 and 8.
- File and line references are under "References" above.

### Do not re-adjudicate

- **Cut from scope:** measuring how often a confirm round catches what delta rounds missed, and what a returned review costs against the rounds it replaces (both #4676's ground); any change to the reviewer roster or reviewer prompts; removing the constant `convergence` field from `converge config` (D-7); a confirm round for standalone `/prep-pr` (#2792), which D-3 supersedes; an override for a `claude-native` review stop; the codex fix loop's cap; a delta read for a returned or re-entered codex review (#4130); review as one skill on every harness.
- **Deferred:** whether a rowless ledger shares the `/prep-pr` ledger path or gets its own → A1's hardening. Whether B2 needs splitting by lane → B2's plan stage, from the real diff size. Whether the changelog repair carry is still worth its proof once a returned review is automatic → A7's hardening. Whether a pull request left unarmed by a repair recipe should return to review by the same rule → after A5, from what the recipes do then. Whether a moved-tip return should have its own cap and not share the finalize-to-impl one → A5's hardening. Whether deleting the special rounds should wait for a codex delta read → A7's hardening, from #4676's measurement.
- **Exit choice:** sprint block, because this rewords three RFCs, an ADR and the headless contract, and the tickets have a merge order.

### Orchestrator brief

- **Drives:** `/sprint-buildout docs/rfcs/0029-one-review-loop.md`, then the tickets through `cw dev-queue` in wave order.
- **Gates:** `sprint-buildout`'s own approve gate. #4278 and #3923 land before B1. B3 is dispatched only after a release that contains B1 is installed (D-14). B2 is ordered after the RFC 0028 tickets that rework the codex review and confirm paths (#4603, #4609, as reported by the pull-in scan; confirm at dispatch). B1 does not merge until a delta round and a returned review have each been seen working in a dispatched row on this machine (`cw review history <T> -c <C>` shows a round with a delta basis). Any operator-only gate a lane configures.
- **Terminal state:** `review.convergence` is gone from config, context and docs; one loop in the stage docs; a commit after review is reviewed with no operator step; `delta-confirm` and the autofix proof are gone; the ADR is accepted; a `clients.yaml` that still names the key loads with a warning.

## Issues

Issues: [milestone 34](https://github.com/mattwwarren/claude-workspace/milestone/34), epics #4677 (I) and #4678 (II).

- **Sprint 1:** #4679 (S1), #4681 (A3), #4691 (A5), #4692 (A6), #4680 (A2), #4693 (A7), #4682 (A1), #4687 (A4)
- **Sprint 2:** #4683 (B1), #4684 (B2), #4685 (B3), #4686 (B4)

Pulled in: #3923, #4278 and #4281.
