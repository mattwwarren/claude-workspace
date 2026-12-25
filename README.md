# claude-workspace (cw)

cw helps you take an issue from ticket to pull request with coding agents, and lets you
check the work at each step. You can work one issue yourself, or have cw start workers
for a queue of them.

## Choose what you want to do

| Task | Who starts the next step | Path |
|---|---|---|
| Work one issue and watch each step | You. `/guided-issue` runs in your own Claude Code session, with no dispatcher and no servers | [One issue](docs/recipes.md#one-issue-guided) |
| Work a queue | Your operator session, which runs one dispatch tick at a time | [Managed queue](docs/recipes.md#managed-queue-agent-issued-ticks) |
| Keep work running | A supervised dispatcher that stays up until you stop it | [Connected dispatcher](docs/recipes.md#connected-dispatcher) |

Start with one issue. Move a repository to the next path when you are ready.

- You choose a path per client (a repository registered with cw), so a new repository can
  stop for your approval while an older one keeps moving. See
  [Mixed clients](docs/recipes.md#mixed-clients-and-automation).
- One dispatcher serves a state directory, whichever clients it works on.
- In a new setup, cw leaves each pull request open for a person to merge.

## Install

You need [Claude Code](https://docs.anthropic.com/en/docs/claude-code),
[uv](https://docs.astral.sh/uv/), git, and the GitHub CLI signed in
(`gh auth status`).

```bash
uv tool install "claude-workspace[mcp] @ git+https://github.com/mattwwarren/claude-workspace.git"
cw skills install
```

The first command installs the `cw` command. The second copies the skills, commands,
subagents and helper scripts from the same release into `~/.claude/`.

[Installing cw](docs/INSTALL.md) covers pinned releases, a development checkout, upgrades,
shell completion and troubleshooting.

## Work one issue

This example uses a repository called `demo` and issue `123`. Both are example names.

**1. Register the repository.**

```bash
cw init demo --path /path/to/demo --branch main --no-auto-merge --no-onboarding
```

The output includes these two lines:

```text
Added client 'demo' to configuration.
  wrote /path/to/demo/.claude/project-config.yaml: pr.auto_merge: false (a human merges)
```

cw never overwrites a merge setting that is already there:

- `unchanged:` means the repository already has an explicit setting, and cw kept it.
- `unset:` means the repository has a config file with no `pr.auto_merge` key. cw may
  still arm auto-merge there. Add `pr.auto_merge: false` yourself if a person should merge.

**2. Start the run.** Open Claude Code in the repository and enter:

```text
/guided-issue 123
```

The run goes through five phases. It stops before anything leaves your machine, changes
host setup or needs your decision. Each answer releases one stop.

| Phase | What you are asked | What to inspect |
|---|---|---|
| Intake | Whether the run ends in a pull request or a local result | The issue, base branch and branch name |
| Plan | Whether to accept the plan and post it to the issue | Files in scope and the acceptance test |
| Implement | Whether to push the branch | The commits, the diff and the test output |
| Review | Whether to push fixes, and which deferred findings to file | The findings and what changed |
| Finalize | Whether to create the pull request | Its title, body and base |

To publish, the repository needs its own `/ship-it` command. Without one, the run ends in
a reviewed local branch. `/setup` can add one.

**3. Check the result.** You have an open pull request with auto-merge off. Read the diff
and merge it yourself.

**Stop at any time** by answering anything other than a clear go, or by closing the
session. To resume, ask where the run stands and then enter `/guided-issue 123` again:

```bash
cw guided status 123 -c demo
```

To undo the setup or abandon the run, see
[Rollback](docs/recipes.md#rollback).

**What has been tested:** this path has been run live on v1.135.0 up to PR creation, in one
session. The merge and a resumed run have not been shown.

## How cw splits a ticket

When a dispatcher works a ticket, each stage runs in its own session:

```text
/harden-ticket <id>      optional, before dispatch: settle open questions on the ticket

clients.yaml -> pipeline.stages + pipeline.executors   (per client; a lane can override)

ticket -> [PLAN] -> [IMPL] -> [REVIEW] -> [FINALIZE]

  each box = one fresh, short-lived session with its own model and backend
             (claude-native | codex | opencode), in the same worktree for the ticket
             OpenCode has no FINALIZE stage

result -> PR open; auto-merge armed only where the repository permits it
          (new setups: off; an existing setup with no `pr.auto_merge` key still allows it)
```

Stages share no conversation. They hand over through:

1. **Ticket comments:** the plan, decisions and findings. This is the lasting record.
2. **`.cw/` in the worktree:** working detail that git ignores. It is safe to lose.
3. **The stage result:** JSON that cw validates against a schema.

**How a ticket advances.** The stage writes its result, and cw validates and records it
when the session stops. The ticket then goes back to PENDING at the next stage, and the
next dispatch tick claims it like any other ticket, within the lane's limits.

**Gates.** A stage can park the ticket instead of advancing it, for example on an open
question, a plan approval or a review approval. The operator session answers. It asks a
person only about product or scope choices, and about the stops that person turned on.

**Why split:**

- Each stage starts with fresh context.
- Each stage can use a different model.
- A stage can be run again without repeating the others.
- Gates sit between stages.
- The board shows every lane by stage.
- Scheduling needs no knowledge of stages.

Guided mode is different: it runs its five phases in one session. Intake is one of those
phases, but it is not a dispatch stage.

`/auto-dev` numbers its own steps Stage 0 to Stage 5. Those are not the dispatch stages
above.

```text
Stage 0: Intake          ← fetch ticket, resolve tracker, origin sync check
Stage 1: Plan            ← draft or validate plan, ambiguity scan, spec+soundness review
Stage 2: Implement       ← spawn impl agent in worktree, push branch
Stage 3: Review          ← spawn review agents, adjudicate findings, fix loop (≤5 cycles)
Stage 4: PR Creation     ← merge gate check, create PR, arm auto-merge where permitted
Stage 5: CI Wait         ← skipped headless (orchestrator concern)
```

## Reference

- [Recipes](docs/recipes.md): files, commands, expected output, stop, recovery and
  rollback for each path
- [Command reference](docs/command-reference.md): every command, skill and ticket status
- [Installing cw](docs/INSTALL.md): install, upgrade, roll back and troubleshoot
- [Dispatch runbook](docs/dispatch-runbook.md): running a queue in detail
- [Configuration reference](config/CONFIG_REFERENCE.md): every setting
- [Session disposition](docs/session-disposition.md): reading how a session ended
- [Operator channel](docs/operator-channel.md) and [PR channel](docs/pr-channel.md):
  notifications for an operator session
- [Headless contract](docs/headless-contract.md) and [events](docs/events.md): the result
  schema and the event bus
- [Architecture](ARCHITECTURE.md) and [decision records](docs/adr/README.md)
- `cw guide`: the operator guide for your installed version

## License

This is free and unencumbered software released into the public domain. See
[UNLICENSE](LICENSE).
