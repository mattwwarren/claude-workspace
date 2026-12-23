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
- The narrowing of ADR-0020 does not reach existing setups, with one exception.
  An explicit `pr.auto_merge: false` on the PR's base branch or in the main
  checkout now also refuses a direct merge, and it binds a branch that sets
  `true`. Where neither copy says `false`, the orchestrator recovery paths that
  merge there stay as they are.
- A later change to how a missing file or key is read must not alter an
  existing setup. cw tells a new setup from an existing one when it registers
  it (#4419): a repository with a config file, a committed config, the
  onboarding marker or another registered client is existing and is left alone.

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
- `src/cw/cli/maintenance.py` (onboarding), and the automation offer
  (`src/cw/cli/guided_offer.py`, `src/cw/guided_automation.py`, #4424).

## Current state and enforcement

Setup and the merge gate follow the rule (#4419):

- `cw init` writes `pr.auto_merge: false` for a new repository before it
  registers the client, and refuses registration where it cannot. `true` needs
  `--auto-merge` and a check of who can merge.
- `check-automerge-allowed`, `arm-automerge` and `check-merge-allowed` in
  `prep_pr_finalize.py` read the main checkout's config and the one committed on
  the PR's base branch, so a branch can tighten the setting but not loosen it.
- The merge sites in the commands, skills, guide, README and operator docs
  require `check-merge-allowed` first. Three places that can send a session to
  merge do not carry it yet: the `next:` text in `park_guidance.py`, the
  recovery hint in `auto-dev-intake-appendix.md`, and the "merge the
  dependency PR" step in `orchestrate-sprint/SKILL.md`. The rule is written
  guidance: nothing stops a session that ignores it.

Still open:

- A missing config file, or a config without the key, allows arming
  (`read_automerge_gate` in `prep_pr_finalize.py`). This keeps existing setups
  unchanged.
- In an existing setup, a repair recipe can arm a PR that was not armed before the repair, where the
  repository allows auto-merge (#2924).

Enforcement:

- `tests/test_prep_pr_finalize.py` pins that an explicit `false` is honored and
  that an unreadable setting refuses. It also pins that a missing file or key
  allows arming.
- `tests/test_prep_pr_finalize_merge_sources.py` pins that the first PR of a new
  setup is left unarmed, and that a branch cannot loosen a `false`.
- `tests/test_setup_checklist_docs.py` pins the merge rule in the documents.
- `test_automate_never_touches_merge_settings` in
  `tests/test_guided_automation.py` and
  `test_automate_finalize_flags_unverified_merge_policy` in
  `tests/test_cli_guided_offer.py` pin that relaxing stage stops leaves merge
  settings alone and that an unverified merge policy is flagged (#4424).
- A1 (#4419) owns setup and the merge default.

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
