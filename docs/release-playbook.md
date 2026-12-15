# Release Playbook — phased RFC → dark release → gated activation

How a multi-phase feature sprint gets from an accepted RFC to a shipped release
in `cw`, without a human touching a merge and without a release ever activating
an auto-actor by surprise.

The one property that makes the whole thing safe: **merged ≠ armed.** Every
behavioural change lands behind a default-off flag, so phases can merge and a
release can ship "dark." Turning it on is a separate, evidence-gated operator
action decoupled from the merge. Per ADR-0020 the operator is the orchestrator
session: it arms the flag itself, after collecting the evidence below, and does
not hand a command to a human.

This is the pattern RFC 0009 (gate recipes) shipped under as v1.18.0, and the
pattern RFC 0010 (native review-monitor) follows. The RFC 0010 sprint is the
worked example throughout.

## The four stages

### 1. RFC with an explicit `Phasing` table

The RFC's `Phasing` table is not documentation — it is the **work breakdown**.
Each row (P1..Pn) becomes exactly one GitHub issue; the row's *Gate* column
becomes that issue's acceptance criteria. Dependencies between phases are
stated in the table and carried onto the issues (`Blocked on P<x> (#<n>)`).

RFC 0010 → issues #1096 (P1) … #1100 (P5), each body derived from the phase's
Design (W-sections) and Gate.

### 2. Incremental merges behind a default-off flag

Phases merge to `main` in dependency order, each as its own PR through the
normal `/auto-dev` pipeline. Because the feature is gated by a **master switch
that defaults to `False`** plus a **per-lane map whose floor is `False`**,
merging a phase changes no runtime behaviour. The code is present, tested, and
inert.

The flag convention (mirror it for every new auto-actor):

- A master opt-in on `OrchestratorConfig`, default `False` — e.g.
  `concierge_enabled` and `review_recipes_enabled` (RFC 0010). A `False`
  master switch short-circuits the entire module.

  **Exception — gate recipes.** `gate_recipes_enabled` shipped dark in
  v1.18.0 and was armed by default in v1.63.0 on the operator's decision: a
  ticket's size alone must never page the operator, who sets the plan before a
  ticket enters the pipeline. Its predicates
  (`cw.reconcile.gate_predicates`) still keep every forbidden-area touch,
  operator `scope_hint: large` and degraded review parked. A forbidden-area
  or degraded-review park goes to the orchestrator for adjudication; an
  operator `scope_hint: large` is the operator's own opted-in human gate (like
  `signoff: operator` and a finalize force-hold), so the orchestrator notifies
  the human instead of approving it.
  Changing any other auto-actor's *shipped default* to armed needs the same
  explicit, recorded decision — that is a product decision, not a recovery
  step (arming a flag in a config file is the orchestrator's call; see below).
- A **per-lane** `dict[str,bool] | None` map on `LaneConfig` (+ a `TicketTask`
  override) resolved most-specific-wins (ticket → lane → hardcoded-off floor),
  so risk is armed per lane, never globally by accident. See
  `resolve_gate_recipe_enabled` for the shape (its floor is on — the
  exception above).

A fresh install therefore auto-does nothing new until it is armed. This is what lets the pipeline
merge aggressively.

### 3. Merge waves (sequence by dependency, parallelise the rest)

Order the phase PRs by the dependency graph, run independent phases in
parallel, serialise only where a phase needs another's code:

RFC 0010 example:

- **Wave 1 — P1 (#1096):** the module skeleton everything imports. Merges
  first. Inert (master switch off).
- **Wave 2 — P2 (#1097) + P3 (#1098):** both depend only on P1 and touch
  mostly disjoint surfaces (events/act-phase vs config plumbing) → dispatch in
  parallel once P1 is in.
- **Wave 3 — P4 (#1099):** needs P1+P2+P3. This is where an unresolved RFC
  **Open Question** is confirmed with the operator *before merge* (RFC 0010's
  OQ2, `auto_fix_ci` semantics) — a product decision, so it goes to the human
  as a batched question (ADR-0020).
- **Wave 4 — P5 (#1100):** docs/tests-only tail (e.g. porting operational
  lessons). Lands last, lowest risk.

Then cut the release (next minor — RFC 0009 was v1.18.0, RFC 0010 targets
v1.19.0) bundling P1..Pn.

### 4. Activation — a separate, evidence-gated operator action

The release ships **dark**. Activation is a deliberate later step, never part
of the release:

1. Opt a lane in via `clients.yaml` (`gate_recipes: {…}` /
   `review_recipes: {…}`).
2. Flip the master switch on in `~/.claude-workspace/orchestrator.yaml`.

The master-switch flip **arms a production auto-actor**, so the orchestrator
session arms it only with evidence in hand: the flag's measured shadow/dry-run
events (or the dogfood lane's clean run), and a rollback it has confirmed is
one flag flip. There is no human `! <command>` handoff (ADR-0020 amends the
earlier rule that arming was a human-only command, never written by an agent).
This is the same posture RFC 0009 used: shipped v1.18.0 dark, then dogfooded on
the `dogfood` lane by opting the lane in and flipping `gate_recipes_enabled`;
disarmed back to the shipped default afterwards. (Gate recipes have since been
armed by default; see the exception above.)

Rollback is symmetric and instant: flip the lane map or the master switch back
to `False` — it takes effect on the next reconcile tick, no redeploy.

## Release mechanics

There are two release-tagging paths, and they are not peers — one is the
default, the other is the exception.

### Two tagging paths

- **`.github/workflows/release-tag.yml` ("Release Tag") is the default,
  primary mechanism.** It fires when the `CI` run for a push to `main`
  completes, and tags only if that run succeeded (#4349). It reads the commit's
  subject and, if the subject matches the commit-subject contract below, tags
  the release and cuts the matching GitHub Release with CHANGELOG-derived
  notes. It runs no tests itself. No extra step is needed for the common case.
- **`scripts/release.sh <version>` is the exception path.** The orchestrator
  runs it when the automated job needs an out-of-band cut, or as a
  stopgap while `release-tag.yml` itself is being diagnosed. The version bump
  in `pyproject.toml` precedes it (`cw.__version__` is resolved dynamically
  from the installed distribution — there is no separate version literal to
  edit).

**Running `scripts/release.sh` successfully does not excuse a failing
`Release Tag` run.** A red `Release Tag` job on the release commit is still a
bug to fix — a wrong commit subject, a workflow defect — even if the tag and
release ended up correct via the manual path. This line exists because of a
real incident: the v1.27.0 and v1.28.0 cuts both used the commit subject
`chore(release): cut vX.Y.Z`, which matches neither accepted form below, so
`Release Tag` failed loudly on both while the manual path silently
compensated — nobody noticed until the pattern repeated.

**Release recovery (#4349).** Release Tag waits for CI and reruns nothing, so
the recovery depends on which run failed:

- **CI failed or was cancelled on the release commit.** Release Tag goes red
  (`release-not-tagged`). Rerun **CI** (`gh run rerun <ci-run-id>`), not Release
  Tag; a green rerun tags the commit automatically. A job timeout shows as
  `cancelled`; the check-run annotation tells it apart ("The job has exceeded
  the maximum execution time").
- **CI needs a code fix.** The release commit is never tagged. Once the fix's
  CI is green on `main`, use `scripts/release.sh <version>` from that commit.
- **Release Tag itself failed or was cancelled after a green CI.** Find the run
  by its name, which carries the tested commit, and keep only the automatic
  runs: a manual dispatch for the same commit has the same name, and rerunning
  a dry-run dispatch keeps `dry_run=true` and publishes nothing:
  `gh run list --workflow "Release Tag" --limit 50 --json databaseId,displayTitle,conclusion,event --jq '.[] | select(.event == "workflow_run" and (.displayTitle | endswith("<full-release-sha>")))'`.
  Open the run and confirm that the failed or cancelled job is `tag-release`
  before `gh run rerun <run-id>`. A run whose only red job is `release-not-tagged`
  means CI failed on the release commit: use the first bullet above, not a Release
  Tag rerun. The tag and release guards keep the rerun idempotent.
  A rerun replays the original event, so before it creates a missing tag an
  automatic run reads the triggering CI run as it is now. It fails unless that
  run is completed, successful and for the checked-out commit. If a later attempt
  of that CI run failed, was cancelled or has not finished, get CI green instead
  (the first bullet above); the green run tags the commit.
  If the rerun fails the same way, check whether the tag reached `origin`
  (`git ls-remote --tags origin v<version>`):
  - **Tag missing** (for example the tag push is refused): cut it with
    `scripts/release.sh <version>` from that commit.
  - **Tag exists** and only the GitHub Release is missing: `scripts/release.sh`
    fails on an existing tag, so do not use it. Check that the tag points at the
    release commit (`git fetch origin tag v<version>`, then
    `git rev-list -n1 v<version>`), then run
    `gh workflow run release-tag.yml --ref v<version> -f dry_run=false`, which
    skips tag creation and creates the release. That dispatch also runs the
    repo-wide drift closer (see the drift bullet below).
- **Manual dispatch** with `dry_run=false` refuses an untagged commit that has
  no successful `CI` run on `main`.
- **Dispatch-drift issues were left open** (the closer failed partway, or the
  job was cancelled or timed out before it finished). A rerun of the automatic
  run does not close them once the release exists, and it goes green. Close them
  by hand, or run `gh workflow run release-tag.yml --ref v<version> -f
  dry_run=false`. The closer's query is repo-wide, so that dispatch also closes
  issues opened for later, unreleased changes. The dry-run list cannot show
  those: `dispatch-guard.yml` opens an issue only when none is open, so a drift
  issue that predates the release also covers later changes. First check whether
  guarded paths changed after the release. Refresh first, because a stale
  `origin/main` or a missing local tag makes the check pass wrongly:
  `git fetch origin +refs/heads/main:refs/remotes/origin/main tag v<version>`, then
  `git log --oneline v<version>..origin/main -- :/src/cw/dispatch/ :/src/cw/reconcile/ :/src/cw/spawn.py`
  (the paths `dispatch-guard.yml` watches; the `:/` prefix makes each path
  relative to the repository root, so the check gives the same answer from any
  subdirectory). If the fetch fails, or `git log`
  fails, or `git log` prints anything, stop and leave the issue open for the
  next release. Otherwise run the dispatch with `dry_run=true` first to see the
  list, then close.

### Release cut and in-flight PRs (#3190)

A PR that was green before a release cut can merge after it with its `CHANGELOG.md` bullet filed inside the freshly released `## [X.Y.Z]` section, because GitHub's squash 3-way merges the diff and ignores the `union` merge driver.

- **At arm time (Layer B).** `prep_pr_finalize.py arm-automerge` refuses (exit 1, `gh_stderr` beginning `changelog_merge_freeze:`) when merging the PR into the current `origin/main` would change a released section; finalize then runs `cw worktree changelog-sync --base main` and re-arms once.
- **At merge time (Layer C).** The last step of CI job `test (ubuntu-latest, 3.13)` runs the same check against a freshly fetched `origin/main` and fails only on a definite violation.
- **What neither covers.** Layer C re-checks only while `test (ubuntu-latest, 3.13)` is still running, and Layer B only when the PR is armed after the cut. A PR armed before the cut whose `test` job had already finished green is not re-checked by anything: when `test (macos-latest, 3.13)` or `gate-changelog` finishes after the cut, GitHub merges it with the pre-cut result. The window runs from the end of `test`'s last step to the merge, which is minutes, not seconds, and it widens by however long the last required check finishes after `test`.

If a PR slips through, `main` fails `check_changelog_frozen` (`[section_changed] vX.Y.Z`): move the hunk back under `[Unreleased]` in a PR, as #3279 did. Closing the window needs `strict_required_status_checks_policy` on ruleset `main-merge`, an admin settings change that is not part of this fix.

That repair PR merges through the normal path, with no admin bypass (#3540). Layer B and Layer C accept a change to a released section only when the merged section text equals the text its release tag captured, so a PR that restores the section to the tag passes and arms. They still reject a change away from the tag, a partial restoration, a removed or duplicated section, and a section whose tag cannot be read. The ruleset `main-merge` has no bypass actors, so before this change a repair PR could not be merged at all without editing the ruleset. `cw worktree changelog-sync` stays strict: it refuses any change to a released section, so do not run it on a repair PR. A restoring PR never triggers it, because it no longer causes a freeze refusal.

### Commit-subject contract

Both paths key off the same machine-parsed commit-subject contract —
`release-tag.yml`'s guard step parses it to decide whether to tag at all, and
`scripts/release.sh`'s own guard (added after the incident above) checks it
too, refusing to proceed on a `chore(release):`-prefixed subject that matches
neither accepted form. The accepted forms, verbatim:

```
chore(release): vX.Y.Z
chore(release): bump version to X.Y.Z
```

Both forms may be suffixed with `(#<PR number>)` — a squash merge appends the
PR number automatically.

`scripts/release.sh`'s guard can be bypassed with
`RELEASE_SH_SKIP_SUBJECT_GUARD=1` for a deliberate, informed override — not a
way to silence the check out of habit; use it only when you have a specific
reason the commit subject won't match and you've confirmed that's fine.

The `dispatch-drift` label is reserved for issues opened by
`.github/workflows/dispatch-guard.yml`. Those issues carry the
`<!-- dispatch-guard-auto -->` provenance marker, which the automated
`release-tag.yml` and manual-tag `release.yml` closers require; applying the
label to a human-filed issue does not make it eligible for automatic closure.
The closers also use GitHub CLI's `--app github-actions` author filter, so
copying the marker into a human-authored issue cannot make it eligible.
For backward compatibility, both closers also recognize the exact attribution
written by the pre-marker guard so existing guard issues are not stranded.

### Pre-cut changelog test set

Before a release cut, run the changelog-machinery tests as a precaution:

```
uv run --extra mcp pytest tests/ -n auto -m release_cut
```

The `release_cut` marker selects the files that cover the changelog machinery:
the freeze check, the sibling-bullet repair, rebuild and sync, the merge-conflict
classifier, and the release-tag and gate workflows. Membership is pinned by
`RELEASE_CUT_FILES` in `tests/test_release_cut_set.py`, which also fails when a
marked file is missing from the registry or the reverse. A new changelog-machinery
test file carries the marker and joins the registry; the guard enforces it.

The set is a fast precaution, not the gate. `scripts/release.sh` runs its own
lint, format, type-check and non-integration test gates; `release-tag.yml` runs
none and relies on the commit's `CI` run.

### Keeping `uv.lock` in sync

**Before cutting a release, ensure `uv.lock` is re-locked to the new version**
(see #1101). The v1.18.0 cut left `uv.lock` lagging at the prior version,
which later shows up as a dirty main checkout that trips `main_checkout_drift`
and eventually freshness-gates dispatch. Re-lock as part of the release, or
the next cut repeats the cycle.

## What does *not* ride the RFC release

Keep the RFC's release bundle to the RFC's phases. Independent work ships on its
own cadence or bundles opportunistically into whatever release is open:

- Standalone fixes (e.g. #1091 docs/install, PR #1102) ship as their own PR.
- Cross-repo parity ports (e.g. #1080/#1081 into `global-claude`) are separate.
- Release-hygiene fixes (#1101) should land *before* the next cut but aren't
  part of the feature.

## The reusable shape (for any repo)

1. An RFC whose `Phasing` table Gate column *is* each ticket's acceptance.
2. A **default-off feature-flag floor** (master switch + per-lane map) so
   incremental merges are inert — merged ≠ armed.
3. Merge waves ordered by dependency, parallel where independent.
4. One bundled release at phase-set completion, shipped dark.
5. **Activation decoupled from the merge** and gated on evidence, with the
   operating session (the orchestrator) as the arming authority (ADR-0020).

Stages 2 and 5 are the load-bearing ones: they are what let an autonomous
pipeline merge and release without a human in the loop, while keeping arming a
deliberate, evidence-backed act separate from merging.

## Related

- `docs/rfcs/0009-gate-recipe-automation.md` — the first sprint under this
  pattern (shipped v1.18.0).
- `docs/rfcs/0010-native-review-monitor.md` — the worked example here.
- `docs/dispatch-runbook.md` — the per-wave `cw dev-queue` dispatch procedure.
- `docs/operator-channel.md` — how activation-time events surface to the operator.
