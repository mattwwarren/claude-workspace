# New PR workflows leave merging to a human

**Status:** Accepted
**Driven by:** #4447 (RFC 0026 decision D-2)
**Amends:** [ADR-0020](0020-the-operator-is-the-orchestrator-session.md)

## Decision

A new PR workflow ends with an open PR and auto-merge off, and a human merges
it, unless the repository's owner has separately opted that repository into
unattended merge. This narrows ADR-0020 for new setups. Repositories already
set up keep the behavior they have today.

## Invariant

1. A new PR workflow leaves an open PR with auto-merge off unless the owner has
   opted that repository into unattended merge.
2. Where a repository has not opted into unattended merge, a PR left open by a
   new PR workflow is merged only by a human. Neither the orchestrator session
   nor the pipeline merges it. The orchestrator keeps its ADR-0020 authority
   over routine in-scope gates.
3. Opting in is a separate, explicit, per-repository decision by the owner.
   Unattended merge is never a default.
4. Relaxing a stage stop or stage approval never changes merge settings, arms
   auto-merge or opts a repository into unattended merge.
5. Repository permissions and rules are verified separately.
   `pr.auto_merge: false` tells cw not to arm auto-merge; it does not stop
   someone who holds merge credentials from merging.
6. An upgrade preserves an explicit existing choice.

## Applies to new setups only

- This decision is not retroactive.
- Repositories with an existing explicit `pr.auto_merge` choice keep current
  behavior.
- This repository also keeps current behavior, because it is an existing setup.
  Its `.claude/project-config.yaml` has no `pr.auto_merge` key, so it relies on
  the current reading of an absent key.
- The narrowing of ADR-0020 does not reach existing setups. The orchestrator
  recovery paths that merge there stay as they are.
- A later change to how a missing file or key is read must not alter an
  existing setup. How cw tells a new setup from an existing one is left to
  A1 (#4419).

## What this means for callers

These surfaces arm auto-merge, tell a session to merge, or create or change the
merge setting. Each must honor the invariant for a new setup:

- `.claude/scripts/prep_pr_finalize.py`: the shared seam
  (`check-automerge-allowed`, `arm-automerge`).
- `.claude/commands/`: `setup.md`, `ship-it.md`, `prep-pr.md`, `auto-dev.md`,
  `auto-dev-finalize.md`, `auto-dev-finalize-appendix.md`, `review-monitor.md`.
- `.claude/skills/`: `cw-session-watch`, `cw-followup`, `cw-orchestration`,
  `orchestrate-sprint`.
- `src/cw/data/GUIDE.md`, `docs/headless-contract.md` and
  `docs/dispatch-runbook.md`.
- `src/cw/stage_verification/finalize_arm.py` and
  `src/cw/codex_finalize/_ship.py`: the codex finalize path.
- `src/cw/opencode_runner.py`: `_finalize_prompt` names auto-merge enablement.
- `src/cw/reconcile/review_recipes/repair_engine.py` and `repair_git.py`:
  re-arming after a repair push.
- `src/cw/cli/maintenance.py` (onboarding), and the offer that B3 (#4424) adds.

## Current state and enforcement

The rule for new setups is not true yet. Today:

- A missing config file, or a config without the key, allows arming
  (`read_automerge_gate` in `prep_pr_finalize.py`).
- `/setup` offers auto-merge with "default yes", and its config template writes
  `auto_merge: true`.
- Headless finalize creates the PR with auto-merge enabled.
- With an explicit `false`, finalize leaves the PR "for the orchestrator to
  merge", and the `cw-orchestration` skill lets the orchestrator run
  `gh pr merge` on that recovery path.
- The salvage recipe in `GUIDE.md` runs `gh pr merge --squash --auto` directly,
  without the seam.
- A repair recipe can arm a PR that was not armed before the repair, where the
  repository allows auto-merge (#2924).

Enforcement:

- `tests/test_prep_pr_finalize.py` pins that an explicit `false` is honored and
  that an unreadable setting refuses. It also pins that a missing file or key
  allows arming, which is the behavior A1 has to separate for new setups.
- A1 (#4419) owns setup and the merge default. B3 (#4424) owns the proof that
  relaxing stage stops leaves merge rights alone.

## Relation to other ADRs

- **ADR-0020** is narrowed. Its Decision says nothing in the pipeline may
  require a human to merge. For a new setup that has not opted in, the merge is
  now reserved to a human. Nothing else in ADR-0020 changes, and its text is
  left as written.
- **[ADR-0012](0012-cw-never-grants-github-review-approvals.md)** is unchanged.
  cw never grants a GitHub review approval. Neither arming auto-merge nor a
  human merge changes that.
- **ADR-0005, ADR-0011, ADR-0014 and ADR-0019** are not touched. This decision
  adds no state writer, status transition, timer or lock.

## Consequences

- A new setup needs a person for every merge until its owner opts in, so
  tickets that depend on a merged predecessor wait for that person.
- Two behaviors coexist: existing setups can still merge unattended and new
  ones cannot. Documentation has to say which one a reader has.
- cw has to be able to tell a new setup from an existing one.

## Alternatives considered

- **Auto-merge as the default for new setups.** Rejected: a first run would
  merge before its owner had seen what the pipeline produces.
- **Bundling merge rights into "automate these stages".** Rejected: agreeing to
  skip a plan review is not agreeing to unattended merges.
- **The orchestrator merging a new setup's PR as a routine gate.** Rejected: it
  makes the open PR a formality and the owner never makes the decision.
- **Treating the config flag as a permission control.** Rejected: it binds only
  cw's own seam. Repository rules and credentials are the control.
- **Rewriting explicit settings on upgrade.** Rejected: it discards a decision
  the owner already made.

## Referenced by

- #4447, #4419, #4424, #4449, RFC 0026 (D-2), ADR-0020, ADR-0027
