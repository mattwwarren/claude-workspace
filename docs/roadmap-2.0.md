# CW 2.0 roadmap

See the [baseline audit and sprint plan](rfcs/0026-guided-autonomy.md#baseline-audit-2026-12-19) for v1.131.0. The release test is whether someone can take one ticket through a real repository, explain who starts the next stage and who can merge, then turn automation off without losing work.

## Choose who starts the next stage

Mix these recipes per client. A team can keep a mature project connected while trying individual phases in a new checkout. After a full guided run, offer to automate the stages the owner selects for that client.

Use the same example repository with a fresh copy of the issue for each walkthrough. Name the paths for the job readers want to do. An experienced operator may still want manual dispatch on a sensitive project.

| Path | What the operator does | What to demonstrate |
| --- | --- | --- |
| Try one issue (novice) | One agent walks through auto-dev one phase at a time. The person decides when to advance. | Set repository boundaries, inspect each result and leave a PR open. No queue ticks or CW servers. |
| Manage the queue (intermediate) | The operator agent runs one tick at a time or manages a session loop. | Process two tickets, handle a blocked decision and end the session. Active workers finish and no new work starts. |
| Stay connected (advanced) | A supervised dispatcher keeps working. GitHub and queue events reach the operator. | Observe a real PR update, recover after a missed event and hand off to another operator. |

**2.0 requirement — leave a new repository’s PR open for a human to merge.** Make unattended merge a separate repository decision. A connected operator can still work in a repository that requires human review. [ADR-0026](adr/0026-new-pr-workflows-leave-merging-to-a-human.md) records this rule. It applies to new setups; repositories already set up keep their current behavior.

## Show the actual files

These are excerpts using existing settings. Start with a disposable clone. Use a dedicated queue for the second and third paths. Merge the examples into existing files. Keep credentials out of the walkthrough.

### Try one issue

Register the checkout in `~/.config/cw/clients.yaml`.

```yaml
clients:
  demo:
    workspace_path: /path/to/demo
    default_branch: main
```

In the repository, set `.claude/project-config.yaml` before the first phase.

```yaml
pr:
  auto_merge: false
```

This tells CW's [finalize helper](../.claude/scripts/prep_pr_finalize.py) to decline auto-merge. A missing file allows it. This flag cannot prevent a credential holder from merging directly. Verify repository rules and worker permissions independently.

The first run may use `gh` and the harness’s own workers. Use a small issue with a testable outcome, such as fixing a CLI help example. Before each phase, show the proposed actions and let the person adjust the repository settings or stop. After each phase, show what changed and wait for permission to continue.

| Existing phase | What to settle before proceeding | Evidence to show |
| --- | --- | --- |
| Intake | Tracker, repository, base branch and permitted remote updates | Correct issue, dependencies and checkout |
| Plan | Files in scope, forbidden areas and acceptance test | Plan and proposed tracker comment |
| Implement | Worktree, test commands and permission to push | Diff, test output and branch |
| Review | Repository rules, reviewers and permission to apply fixes | Rules actually loaded, findings and any changes |
| Finalize | Required checks and permission to publish the PR | PR URL, correct head, auto-merge off and no merge |

Today's interactive [auto-dev](../.claude/commands/auto-dev.md) chains phases and can skip approvals. Test the packaged phase commands individually before publishing a recipe. Preserve the parent command’s preflight and PR hygiene checks, verify context survives each handoff, and resume after an interruption without duplicating a push or PR. [`/guided-issue`](../.claude/skills/guided-issue/SKILL.md) calls the existing phases and pauses before anything leaves the machine, changes host setup or needs the person's decision; it has been run live on v1.135.0 up to PR creation, in one session (#4422). The merge and a resumed run have not been shown; the [rehearsal record](rfc-0026-a2-guided-rehearsal-2026-12.md) lists what is left. Keep the person’s one-time decisions separate from reusable repository settings.

### Manage the queue

Inspect `cw dev-queue tasks -c demo` and `cw config concurrency get -c demo`. With only the intended ticket eligible, `cw dev-queue run -c demo --once --max-parallel 1` runs a real dispatch tick. It can launch a worker. The cap limits concurrency and does not select a ticket. Inspect the row again before deciding whether another tick is needed. Waiting alone cannot supply the next tick.

Keep both files. To make the limit explicit in `~/.claude-workspace/orchestrator.yaml`, use the following.

```yaml
per_client_ceiling:
  demo: 1
```

Check the effective limit again because runtime overrides take precedence. Start with agent-issued ticks. For continuous dispatch during a session, test `cw dev-queue run -c demo` in the foreground. Close the operator normally and then simulate an unexpected exit with one active worker and another task pending. Require the worker to finish, the pending task to stay pending and the next operator to recover the result. Until both cases pass for a harness, teach explicit ticks there. The [operator-exit matrix](rfc-0026-b4-operator-delivery-2026-12.md#operator-exit-matrix) shows which cases have passed.

### Stay connected

Keep the same limit for the first connected run. Start `cw queue-channel serve` and `cw pr-channel serve`, connect the [PR event producer](pr-channel.md) and the [operator subscription](operator-channel.md), then use `cw dev-queue serve --supervised -c demo` in place of the foreground loop. The operator topic shares the queue server. Show the actual subscription files for each supported harness. Reconcile PR and queue state on reconnect because the PR stream has no replay.

For Claude, the repository’s `.mcp.json` can use the [queue](../config/cw-queue-events.mcp.json.example), [operator](../config/cw-operator-events.mcp.json.example) and [PR](../config/cw-pr-events.mcp.json.example) proxy examples. Substitute the client name and verify the service addresses. For example, the operator entry alone looks like this.

```json
{
  "mcpServers": {
    "cw-operator": {
      "command": "cw",
      "args": ["operator-channel", "proxy", "--client-id", "demo"],
      "env": {"CW_OPERATOR_EVENTS_BASE_URL": "http://127.0.0.1:8789"}
    }
  }
}
```

For Codex and OpenCode, test the [existing watchers](operator-channel.md#codex-and-opencode). These poll local state and queue alerts in an existing session. A successful queue acknowledgment proves acceptance only. Verify the operator actually wakes and handles the event.

After testing two independent tickets and checking capacity, optionally raise the same orchestrator limit.

```yaml
per_client_ceiling:
  demo: 2
```

Check lane limits too. Adding servers requires no concurrency increase. To step back down, stop the supervisor, verify the dispatcher has exited, inspect active work, disconnect the event producer and subscriptions, then restore the previous limit.

## Train a new client while the server runs

Use one dispatcher. Let a mature client keep processing work while a new client waits for decisions. The dispatcher owns enforcement. A setup skill can explain the choices and write the configuration, but it may be offline when a worker finishes. [ADR-0027](adr/0027-training-approvals-apply-once-and-the-dispatcher-enforces-stops.md) records this split.

### Available today

This example replaces the minimal `clients.yaml` example above. The new client uses its default lane so the hold applies to ordinary enqueues. Keep `pr.auto_merge: false` in that repository as well.

```yaml
clients:
  mature:
    workspace_path: /path/to/mature
  demo:
    workspace_path: /path/to/demo
    lanes:
      - name: default
        max_parallel: 1
        gate_recipes:
          auto_adopt_clean_plan: false
          auto_approve_clean_review: false
        finalize_gate: manual
```

- The [recipes](dispatch-runbook.md) control automatic release when a worker already requested approval. Disabling them cannot force a successful stage to pause.
- [Manual finalize](../src/cw/dispatch/routing/stage_walk.py) holds the normal review-to-finalize transition. `signoff: operator` covers the same boundary. Combining them does not add an earlier stop.
- Releasing finalize allows PR creation. Human merge remains a separate decision. Verify any other lanes independently.

### Proposed 2.0 behavior

Let the owner select which stages require approval before starting. A training run might allow planning, pause before implementation to inspect scope, pause before review to inspect the pushed diff, and pause before finalize to inspect findings. To prevent a push, set that boundary before implementation. [Intake is a phase of auto-dev](../.claude/commands/auto-dev-intake.md) with no separate [dispatcher stage](../src/cw/models/enums/pipeline.py). Use the interactive rehearsal for finer decisions inside a stage.

Test with one mature and one training ticket. The training ticket must stay stopped through repeated ticks, a restart and an automatic recovery attempt while the mature ticket advances. Show the evidence and next action at each stop. Test direct stage entry, resumed work and workers that report several stages in one result. Constrain those workers before they start. A dispatcher cannot prevent an action the worker already took.

### Offer automation after a full guided run

Each approval during training applies once. After the person completes every phase on one issue, show the result and ask once about future tickets. Skip the offer on a partial, failed or abandoned run ([ADR-0027](adr/0027-training-approvals-apply-once-and-the-dispatcher-enforces-stops.md)).

For a repository where CW has verified the PR will wait for human merge, show the open PR and its diff, then use this prompt.

> You’ve completed a guided run in `demo`. CW can run some or all of these stages automatically on future issues. Which stages would you like to automate?
>
> CW will still open a pull request for you to review the diff and decide whether to merge.

List the stages the person just tried, with none selected by default. Let them select individual stages, select all or keep the current settings. For a repository without a PR workflow, describe where work stops and how to inspect the changes instead. If the merge policy is unknown, flag it before offering to automate publication.

`/guided-issue` now makes this offer with `cw guided offer` and `cw guided preview` (#4424). The person saves the previewed change with `cw guided apply` and restores it with `cw guided undo`; the session runs neither. A PR run is offered only when its required checks finished green.

Preview the client’s configuration diff before saving. Apply only the selected changes to future tickets. Keep merge permissions, required checks and other clients unchanged. Show how to restore guided operation.

Test that declining or dismissing the offer leaves configuration untouched. Accept automation for planning and review only, then verify the next issue still pauses before implementation and finalize and leaves the PR open.

## Resolve these conflicts first

- **Merge defaults.** Test an absent config, an existing project and a PR that changes its own config. Verify that a new setup produces an unmerged PR with auto-merge disabled, as [ADR-0026](adr/0026-new-pr-workflows-leave-merging-to-a-human.md) requires for new setups. Preserve deliberate 1.x choices on upgrade. A pre-finalize hold such as `--hold-finalize` stops earlier than the desired PR handoff.
- **One dispatcher.** [The lock](dispatch-runbook.md) covers the entire state directory, and [ADR-0028](adr/0028-one-dispatcher-per-state-directory.md) makes one dispatcher per state directory the rule. A scoped loop for one client prevents a separate manual tick for another. An unscoped loop can pick up eligible work from other projects. Use lane gates for concurrent operation and test the scope of each hold. Never recommend bypassing the lock.
- **Installation scope.** [Onboarding](../src/cw/cli/maintenance/_client_setup.py) registers MCP servers, grants a user-wide Claude allowlist entry, installs a hook and writes repository guidance together. Registration and running a server are separate actions. Skipping onboarding skips all four. Test which pieces a clean install actually needs.
- **Who can approve.** [ADR 0020](adr/0020-the-operator-is-the-orchestrator-session.md) assigns routine decisions to the orchestrator. For new setups that have not opted into unattended merge, [ADR-0026](adr/0026-new-pr-workflows-leave-merging-to-a-human.md) reserves the merge to a human. In each walkthrough identify decisions reserved for a person, demonstrate a refusal and explain who can resume the ticket.

## Audit what each tool already does

Start with review instructions. [Claude Code Review](https://code.claude.com/docs/en/code-review) reads `REVIEW.md` from the base or default branch. [Codex GitHub review](https://learn.chatgpt.com/docs/third-party/github) documents `AGENTS.md` with a `## Code Review Rules` section. [Local Codex discovery](https://learn.chatgpt.com/docs/agent-configuration/agents-md) takes at most one instruction file per directory. A fallback filename cannot reliably add a second file alongside `AGENTS.md`.

CW runs [generic Codex turns](../src/cw/codex_review/__init__.py) and a [Claude review phase](../.claude/commands/auto-dev-review.md). Both already have a path for [default-branch review extras](../src/cw/codex_review/_context/_default_branch_config.py). Test these paths separately from hosted reviews. Coordinate with [RFC 0025](rfcs/0025-one-review-engine-skill.md) before introducing another source of review rules.

1. Give each instruction source a distinct, observable review rule. Exercise root and nested files, conflicting rules and a change to the rules in the PR itself.
2. Record which rules reached each reviewer, from which revision, and whether any were applied twice. Only consider passing trusted `REVIEW.md` explicitly where the test proves a gap. Avoid copying rule text between files during installation.
3. Repeat the comparison for skill discovery, model settings, permissions, worktrees and event delivery. For each CW workaround, identify the native replacement, remaining gap and regression test before removing it.

### Harness coverage for release

Target all three paths on Claude Code, Codex and OpenCode. Publish a matrix with a tested version and result for each combination. Exercise phase handoff, repository instructions, worker permissions, session exit, human merge and notification delivery separately. If OpenCode lacks a capability, document the exact gap and tested fallback. For example, keep manual and queue operation available if unattended wakeup fails. Require a live demonstration before promising event delivery.

## Release sequence

[Milestone 31](https://github.com/mattwwarren/claude-workspace/milestone/31) tracks the tickets. Two of them come before the new stage stops: [S3](https://github.com/mattwwarren/claude-workspace/issues/4447) records the decisions as ADRs, and [S4](https://github.com/mattwwarren/claude-workspace/issues/4448) audits today's code against the existing ones. [A5](https://github.com/mattwwarren/claude-workspace/issues/4449) repeats that audit on the release candidate before A4 gives its go or no-go recommendation.

The [A5 re-audit](rfc-0026-a5-conformance-audit-2026-12.md) was repeated on the final tree of 2026-12-26 and gives the verdict `fail`: one decision clause, relaxing and holding stops in a live queue, lacks a live step that the operator's acceptance does not name. The report also names the live evidence that the operator accepted as missing.

Pulled in since the S4 audit:

- Guided work: [#4534](https://github.com/mattwwarren/claude-workspace/issues/4534), [#4535](https://github.com/mattwwarren/claude-workspace/issues/4535)
- Plan review: [#4464](https://github.com/mattwwarren/claude-workspace/issues/4464), [#4506](https://github.com/mattwwarren/claude-workspace/issues/4506)
- Auto-merge on required CI checks: [#4539](https://github.com/mattwwarren/claude-workspace/issues/4539)
- CI and test reliability: [#4496](https://github.com/mattwwarren/claude-workspace/issues/4496), [#4521](https://github.com/mattwwarren/claude-workspace/issues/4521), [#4540](https://github.com/mattwwarren/claude-workspace/issues/4540), [#4549](https://github.com/mattwwarren/claude-workspace/issues/4549), [#4553](https://github.com/mattwwarren/claude-workspace/issues/4553), [#4554](https://github.com/mattwwarren/claude-workspace/issues/4554)
- Defects that the A4 rehearsal found: [#4563](https://github.com/mattwwarren/claude-workspace/issues/4563), [#4564](https://github.com/mattwwarren/claude-workspace/issues/4564), [#4565](https://github.com/mattwwarren/claude-workspace/issues/4565), [#4566](https://github.com/mattwwarren/claude-workspace/issues/4566), [#4567](https://github.com/mattwwarren/claude-workspace/issues/4567)
- Module split and docs split: [#4579](https://github.com/mattwwarren/claude-workspace/issues/4579), [#4583](https://github.com/mattwwarren/claude-workspace/issues/4583)

1. **Prove the smallest workflow.** Run the tool audit alongside a clean install with no existing CW services or inherited permissions. Show each file change, each phase result, one blocked ticket and the stop procedure. Repeat with a second registered project and verify its work stays untouched. Confirm the first run needs no dispatch tick.
2. **Write the reader paths.** Start the README with the three choices and one worked example. Move the command inventory into reference material. Follow the links through [installation](INSTALL.md), [dispatch](dispatch-runbook.md), [configuration](../config/CONFIG_REFERENCE.md) and troubleshooting. Give each procedure a prerequisite, an observable result and a recovery step. Remove internal issue history from instructions. Check links, command help and YAML against the release wheel.
3. **Make setup repeatable.** Trial the checklist as a configuration skill. Ask which repository, harness and actions are allowed. Preview repository and machine changes separately, preserve existing settings, verify the effective limits and required checks, and show how to undo each edit. Run twice and require an empty second diff. If a required safeguard cannot be verified, identify the missing evidence and stop setup before dispatch. Add code only for gaps the walkthrough reproduces.
4. **Prove continuity and upgrade.** Exercise the remaining paths on each supported harness. Disconnect events, restart the supervisor, verify no duplicate work, then return to manual dispatch. Rehearse an upgrade from 1.x with existing hooks, permissions and queue state. Document any deliberate default change and rollback before release.

## Decide what to retire

A first local sample found 23 Claude Code session files with direct CW commands in this project's main checkout from August 24 through December 13, 2026. Counting each command once per file, 19 used `dev-queue tasks`, 16 used `add`, 14 used `requeue` and 11 used `approve`. Teach inspection and recovery early. These are attempted commands, including possible failures.

The sample matched shell commands at the start of a Bash tool call or after shell separators. It misses wrappers, worktrees, other harnesses and services started elsewhere. Before proposing removal, sample those separately, inspect callers in skills, hooks, scripts and CI, and distinguish rare recovery commands from obsolete paths. For every removal candidate record the replacement, compatibility impact and a test. Keep unsupported conclusions out of the release notes.
