# A clean default-branch merge never causes a review; merge at most once, only on conflict

**Status:** Accepted
**Driven by:** #2979 (follow-ups #2980, #2991, #2996, and the narrowing of #1823, #2815, #2918); amended by #2980 (the conflict-resolution round), #3190 (the release-cut CHANGELOG exception), #2990 (the REVIEW gate probes dispatch-driven rows) and #2994 (the REVIEW staleness tip check runs before `dev_queue_lock`, bounded per tick); amended again by #3861 (a second trigger for the one merge: GitHub DIRTY while the local probe is clean, non-default base only)

## Decision

How a ticket branch meets `origin/<default>` follows three rules:

1. **Behind is not a reason to act.** A branch or PR that is merely behind the
   default branch is never merged, rebased, force-pushed or parked for that
   alone. GitHub merges a clean branch itself. Finalize Step 4c.5 treats
   `MERGEABLE` + `BEHIND` as no action (`behind_default_no_action`).
2. **Merge at most once, and only on a conflict.** Every site that used to
   merge or rebase on "behind" asks `cw worktree merge-probe` first and merges
   `origin/<default>` (a plain `git merge`, pushed with a plain push, never a
   rebase or a force-push) only when the probe reports a conflict. A merge that
   carries a conflict resolution is reviewed by `cw review converge
   delta-confirm` over the resolution alone (#2980), and by a normal full round
   whenever that review is refused. One exception: a merge of
   `origin/<default>` into a clean PR whose only purpose is to re-home a
   CHANGELOG hunk that a release cut misplaced (`cw worktree changelog-sync`,
   #3190). Its tree is not the one git writes (CHANGELOG.md is rebuilt), so
   the tip rule reads it as a hand edit of a clean merge and offers it to `cw
   review converge delta-confirm`; two such merges after the same clean round
   are refused as `multiple_resolutions` and get a normal full round. That
   cost is accepted: the alternative is a corrupted released section on the
   default branch.
3. **A clean merge never causes a review.** The clean-mode tip rule tolerates a
   merge of `origin/<default>` exactly when git itself would write it
   (`git merge-tree --write-tree` of its parents reproduces its tree), whatever
   files it touches and on every loop backend.

Where this ADR names `origin/<default>`, a row with a `base_branch` reads that
base instead (ADR-0024, RFC 0020 S3a): the merge-target reads in review
convergence, approval, the repair fence and the scope guard. The review engine,
its guard set and manifest, the attestation rules and the review configuration
stay on `client.default_branch`.

## Invariant

1. **One probe, one spawner.** `cw.merge_probe.merge_tree` is the only
   spawner for the probe, the tip rule and the REVIEW gate. Two separate,
   pre-existing callers spawn their own `git merge-tree --write-tree
   --name-only` with their own exit-code handling and NUL parsing:
   `repair_git._conflict_set` in `cw.reconcile.review_recipes` (which files a
   repair must touch) and the conflict listing in `cw.pr_feedback` (which
   files an adopted PR conflicts on). They answer different questions and are
   deliberately left alone. `repair_proof.prove_tree_unchanged` in
   `cw.reconcile.review_recipes` (the clean-sha carry proof, #3375) is a
   further caller of `merge_tree`. `.claude/scripts/check_changelog_frozen.py
   --merge-into` (#3190) is a third, outside `src/`: it is stdlib-only, cannot
   import `cw`, and is deliberately left alone as well. `cw worktree merge-probe` exits 0 (`up_to_date` or
   `clean`: no merge), 1 (`conflict`: merge once and resolve) or 3
   (`unavailable`: do not merge). It is read-only and **never fetches**: every
   caller fetches `origin/<default>` first. Each shell fence (`/prep-pr` Step
   1, finalize's pre-PR sync, Stage 2, the review appendix's fallback) captures
   that fetch's exit status and, if the fetch failed, does not probe: it
   prints `PROBE_RC=skipped PROBE_STATE=skipped` and the site logs
   `merge_probe_unavailable`. The Python fix dispatch (`dispatch_fix_agent`)
   is the one exception: it fetches through the tick's bounded fetch gate
   and, when that fetch degrades (an expiry or a gate skip, never raised, so
   the row is not reverted, ADR-0014), still probes the local tracking ref and
   prepends a friction note that the check used a possibly stale ref. It
   merges nothing: a probe-reported conflict, stale ref or not, raises with the
   worktree untouched. Shell callers merge only
   when the exit code is 1 AND the JSON `state` is `conflict`: exit 1 is also
   what a crash yields, and a probe that never ran is not a conflict.
2. **"At most once" is structural, not a marker.** After one merge,
   `origin/<default>` is an ancestor of HEAD, so every later probe says
   `up_to_date`. A later, genuinely new conflict (main moved again) is still
   seen.
3. **No probe git under `dev_queue_lock`.** The `branch_behind_main` gate's
   probes run in `consume_completed_sessions` before the lock, against a
   lock-free queue snapshot, bounded per tick (at most 20 probes and a 30 s
   budget checked before each probe, so the worst case is the budget plus one
   probe of up to three git calls at 10 s each), and reach the in-lock predicate through a scope that ends with the
   locked section. The sweep resolves a dispatch-driven row's worktree (#2990)
   with one local `git branch --show-current` per candidate before the cap;
   candidates are bounded by the RUNNING REVIEW rows a pending event names, and
   a worktree that fails to resolve or to verify is skipped (fail open) (the precompute-outside-the-lock pattern of
   `dispatch/pr_gate.resolve_stale_pr_ticket_ids`; ADR-0019 bounds subprocesses
   under `sessions_lock` only, so keeping this gate's git off `dev_queue_lock` is
   this ADR's own rule). The REVIEW staleness gate (`review_gates` gate 3)
   follows the same rule for its tip check (#2994): `consume_completed_sessions`
   runs it before the lock, in `dispatch/review_tip_sweep`, on a lock-free queue
   and state snapshot, and the locked gate reads the verdict. The check is
   rev-parse, merge-base, rev-list and one `git merge-tree --write-tree` per
   merge in the span. Every one of those calls has a 10 s timeout
   (`PROBE_TIMEOUT_SECONDS`), and the per-merge loop runs under a 30 s
   wall-clock budget (`TIP_CHECK_BUDGET_SECONDS`) checked before each merge, so
   the worst case is the four git calls before the loop plus the budget plus
   one merge (up to three git calls of 10 s each); a timeout or a spent budget
   reads as stale (fail closed). That bound is per row. Per tick the sweep runs
   at most 10 checks under a 30 s budget checked before each check (so the tip
   checks' worst case is that budget plus one check), and always runs at least
   one, so the queue shrinks. The bound covers the tip checks only: planning a
   row (`plan_review_staleness`: one local `git rev-parse HEAD`, one
   `git branch --show-current` for a dispatch-driven row, a ledger read) runs
   for each pending event up to the cut before the cap is consulted, and the
   locked gate plans again. A row beyond the bound is deferred, not decided: its
   event stays pending and its row stays RUNNING until a later tick. The locked
   gate applies a verdict only on an exact `(client, ticket, reviewed_sha, HEAD)`
   match; on a miss, or when no sweep ran (an unreadable queue, state or client
   config), it runs the tip check inline and uncapped, and a miss logs a
   WARNING. That fallback is the accepted exception to the bounded-prefetch
   rule (ARCHITECTURE section 7 item 16): the router mutates the row before it
   reaches the gate, so it cannot defer there, and an inline answer is correct
   for current inputs; the normal path has no misses and a test pins that. A
   single-row caller (CLI settle, `cw spawn complete`, reconcile, Stop-hook)
   checks inline as before.
4. **The REVIEW gate fails open.** Anything but a probe-reported `conflict`
   (an error, a timeout, a skipped probe, no verdict) does not park.
5. **The tip rule fails closed.** A conflict resolution, a hand edit, an
   octopus, a merge of a non-default commit, a commit of the branch's own, a
   `merge-tree` timeout, a git older than 2.38 and any unreadable state stale
   the tip, and `verify-tip`'s `detail` names the first offending commit and
   the reason.

## What this means for callers

- `/prep-pr` Step 1, finalize's pre-PR sync, Stage 2's branch freshness and
  the review appendix's direct-execution fallback probe before they merge; the
  Python fix dispatch probes and refuses to dispatch on a conflict (it merges
  nothing); `review-monitor` merges once only on a PR GitHub reports `DIRTY`.
- `verify-tip`, `finalize`, `converge init` / `status` and the REVIEW staleness
  gate share `default_merge_only` / `default_merge_rejection`; there is no
  loop-backend allow-list and no exempt-path list.
- The `branch_behind_main` disposition keeps its persisted name and now means
  "conflicts with the default branch".
- PR attention also treats BEHIND as no-action: `pr_hydrate` Row 1 and
  review-monitor's `merge_blocked` attention state recognize DIRTY conflicts.
  BEHIND alone does not escalate, and CI failures or review requests retain
  their own attention states.
- The overlap-based delta confirm round (#2918) is retired: its only eligible
  shape is now always tolerated. `kind: delta` is recorded again, by the
  conflict-resolution round (#2980): when `verify-tip` rejects a move as
  `not_textually_clean` and reports `delta_confirm_eligible: true` (exactly one
  default-branch merge after the last clean round carries a resolution or hand
  edit, and the ledger is converged with an independent confirm), finalize
  Step 4.0b starts `cw review converge confirm-job delta`. The job runs
  `cw review converge delta-confirm`, which reviews the diff from
  the tree `git merge-tree --write-tree` writes for that merge's parents
  (conflict markers left in) to the merge commit's own tree, with the branch's
  own hunks in those files as context, on the ledger's confirm backend for
  every loop backend. Its eligibility shares `default_merge_rejection`'s span,
  own-commit and per-merge checks (`classify_merge`, `merge_outcomes`), and it
  refuses more than one resolution, an empty resolution and a resolution that
  adds a conflict marker. The re-run `verify-tip` is the sole decider.
- The resolution round has no per-client key, for the same reason as the
  BEHIND rule: the operator's rule is unconditional. The switch that forces a
  full round for every merge is the existing `review.default_merge_tolerance:
  false`. The resolution round is a narrower review than a full round and ships
  on by default; that trade is accepted here.

## Consequences

- **Strict-protection repos without a merge queue.** GitHub reports `BEHIND`
  only when up-to-date branches are required; there a `BEHIND` PR cannot merge
  and an armed auto-merge waits. The rule is unconditional, with no per-client
  key; the operator's "Update branch" button is a clean merge and never stales
  a ledger.
- **False conflicts are fail-closed.** A GitHub update-branch merge, a
  `rerere`-resolved merge, an author-local `-X` option or custom driver, or an
  ort difference across git versions can make a clean merge look hand-edited,
  so the tip reads stale and a normal round runs. Not overridable per merge;
  the only knob, `review.default_merge_tolerance: false`, is stricter.
- **`/prep-pr` has no Step 4c.5 backstop**, so its `unavailable` fallback
  (proceed with no merge) is weaker than finalize's.
- **The codex lane's post-loop reconcile stays strict**: a clean merge landing
  between a codex loop's end and its confirm round reopens the ledger. A narrow
  window that slightly contradicts rule 3, fail-closed.
- **The REVIEW gate runs only on the consume path.** It probes every REVIEW row
  whose worktree `resolve_task_worktree` resolves: the stamped `worktree_path`,
  or for a dispatch-driven row (which carries none; dispatch stamps the path on
  the Session) the branch-derived worktree whose checked-out branch matches the
  row's branch (#2990). The single-event settles and reconcile's recovery
  install no verdict (fail open), and finalize Step 4c.5 handles a conflict
  downstream.
- **A REVIEW completion can wait a tick or more.** Behind a backlog of more
  than 10 checkable rows (or slow checks spending the 30 s budget), the sweep
  holds the later events behind the dispatch cursor (INFO `review_tip: N
  completion event(s) held for a later tick`). Their rows stay RUNNING and
  unchanged; nothing is decided from the skip (#2994).
- The review-staleness gate's tip check (run pre-lock since #2994) now runs one `merge-tree` per
  merge in the span, each git call under a 10 s timeout and the loop under a
  30 s budget checked before each merge (invariant 3).
- **`verify-tip` and `finalize` refresh the default branch once.** They fetch
  only `origin <branch>`, so a clean merge of default-branch commits newer than
  the local `origin/<default>` (made by a human or GitHub's "Update branch")
  reads stale (`non_merge_commit`, `second_parent_not_on_default` or
  `no_default_ref`). For those three reasons alone they run one bounded
  `git fetch origin <default>` (10 s) and ask again once; the fetch names an
  explicit `+refs/heads/<default>:refs/remotes/origin/<default>` refspec, so a
  single-branch clone, whose configured refspec tracks only the ticket branch,
  still gets its tracking ref. A failed fetch keeps the stale verdict. `converge init` / `status` and the in-lock gate never
  fetch it, so they can still read such a merge as stale (fail closed).

## Amendment: the REVIEW gate probes dispatch-driven rows (#2990)

**Decision:** the `branch_behind_main` REVIEW gate widens from rows with a
stamped `worktree_path` to every REVIEW row whose worktree
`resolve_task_worktree` resolves (see Consequences). The gate stays
narrowing-in-effect: it parks only on a probe-reported `conflict`.

**Why:** RFC 0020 runs every epic child as a dispatch row, and its D-8 relies on
ADR-0022 applying to each ticket against its own base. A gate inert for every
dispatch row would leave that unenforced.

**Bounds kept:** conflict-only (a merely-behind or textually clean branch never
parks), fail open on every git error, skipped probe or unresolved worktree, no
probe git under `dev_queue_lock` (invariant 3), and the per-tick cap and budget.
The checkout check (`git branch --show-current` per candidate) runs before the
cap and is bounded by the candidate count (invariant 3).

## Amendment: the REVIEW staleness tip check runs before the lock, bounded per tick (#2994)

**Decision:** the REVIEW staleness gate's tip check (`tolerates_review_move`, git)
moves out of `dev_queue_lock` into a pre-lock sweep
(`dispatch/review_tip_sweep`), at most 10 checks and a 30 s budget checked
before each check per tick. The locked gate reads the verdict and applies it
only on an exact key match (invariant 3).

**Why:** the gate ran up to a per-row worst case of the four prelude calls, the
30 s merge budget and one merge, inside `dev_queue_lock`, for every pending
completion, with no per-tick cap. A slow default-branch fetch state could stall
every queue writer for minutes.

**Bounds kept:**

- **Deferral, never a decision.** The sweep returns a strict prefix of the
  pending events. The first row it cannot afford, and every event behind it,
  stays pending behind the dispatch cursor; the row stays RUNNING and untouched
  and a later tick checks it. A row is never read as stale or fresh because of a
  skip. At least one check runs per tick, so the queue shrinks.
- **The completed-silent backstop leaves a held row alone.** A held event leaves
  its row RUNNING while its DAEMON session is already COMPLETED. The backstop
  (`reconcile/tasks/backstops.py`) would revert that row to PENDING and clear
  its `session_id` once the 60 s completion grace passed, and the deferred
  event would then match no RUNNING row, dropping the recorded result. So
  `backstop_targets` treats a COMPLETED session whose SESSION_COMPLETED event is
  still pending for the dispatch consumer as inside its grace, in both the
  lockless dirty-check capture and the in-lock revert. The exemption ends when
  the consumer consumes the event; a TIMED_OUT session is unaffected, and so is a
  session reconcile already dispositioned (`recovery_disposition` set, for
  example a codex-harvest orphan park), which only the backstop can honour. If the
  dispatch loop is not running, such a row waits for the consumer rather than
  being reverted.
- **Inline fallback.** A verdict-key miss under an active scope, or no sweep (an
  unreadable queue, state or client config), makes the locked gate run the tip
  check inline, uncapped, with a WARNING for a miss. Deferring from inside the
  router is unsafe because mutations precede the gate. The normal path has no
  misses, and a test pins that.
- **What the bound covers.** The cap and the budget meter the tip checks. The
  per-event planning reads (`git rev-parse HEAD`, `git branch --show-current`
  for a dispatch-driven row, a ledger read) run for each candidate event up to
  the cut and again in the locked gate; they are local and bounded by the
  pending events, and not metered.
- **`cw spawn complete`** advances the dispatch cursor only when its own event is
  the first pending one, so it never skips an event the sweep held back.

## Amendment: a DIRTY epic-child PR whose local probe is clean (#3861)

GitHub's conflict check ignores the `CHANGELOG.md merge=union` driver, so two sibling epic children that each append a bullet to the same `### Fixed` hunk show `DIRTY` on GitHub while `cw worktree merge-probe` is `clean`. `cw worktree changelog-sync --union-conflict` is a second trigger for the same one merge: it fires only when HEAD and `origin/<base>` both changed `CHANGELOG.md` since the merge-base, only for a non-default base, and makes one plain `git merge --no-ff` (git's union output; a released section that would change still takes the rebuild path). There is still at most one merge, merges only (no rebase, no force-push), and the tip rule tolerates the plain merge. The recipe route (`repair_changelog_conflict`) is not used: it requires a completed row and a force-push, and this row is parked at finalize.

## Amendment: the `branch_behind_main` gate also covers IMPL (#4145)

The gate also parks an IMPL completion whose branch conflicts with its base.
Invariant 3 applies unchanged to IMPL: the consume-path sweep probes RUNNING
IMPL and REVIEW rows a pending event names, under the same cap and budget, and
the Stop hook probes the session's RUNNING IMPL row before it takes
`sessions_lock` and installs the verdict around the locked section, so no probe
git runs under either lock. Invariant 4 applies to IMPL too: a skipped,
unavailable or missing probe advances. The #2421 unconcluded-merge gate keeps
precedence at the IMPL rung. Merges stay merges: the re-run IMPL resolves the
conflict with one merge of `origin/<base>`, never a rebase or force-push.

A park already made is held. Sentinel routing never rescues a non-RUNNING
`branch_behind_main` row on a replay from the session that owns it: the row is
not written and the session still completes. This adds no probe and no gate to
any reconcile route.

On codex, cw starts that merge for any conflicting IMPL row, repair or not, and
the turn resolves it; the `merge_conflict_with_default_branch` block is removed.
An entry that would advance past S2 with no turn resumes instead when its base
conflicts.

## Amendment: a fix dispatch parks on a base-merge conflict (#4182)

The fix dispatch still merges nothing. When merging `origin/<base>` into the
fix branch would conflict, the row now parks `BLOCKED_ON_USER` as
`fix_dispatch_merge_conflict` and keeps its handoff until an operator merges,
commits, pushes and requeues. The fix-pending rule is not the tip rule: it marks
nothing reviewed, so it accepts hand-resolved base merges, and the next full
round reviews the merge.

## Alternatives considered

- **Review only the conflict resolution.** Deferred from #2979 and adopted in
  #2980: a conflict-resolution merge is reviewed over the resolution alone, and
  a normal full round remains the fallback whenever that round is refused.
- **A marker file recording "already merged once".** Rejected: the ancestry of
  `origin/<default>` already says so, and a marker would also block a
  legitimately new conflict after main moves again.
- **A per-client BEHIND policy key.** Rejected: the operator's rule is
  unconditional, and the strict-protection workaround is a clean merge.
- **Keeping the delta confirm round.** Rejected: under rule 3 its eligible
  shape is unreachable, so it would be dead code.

## Referenced by

- #2979, #2980, #2991, #2996, #1823, #2815, #2861, #2918, #2990, #2994
