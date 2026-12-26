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

[Work one issue](docs/work-one-issue.md) walks through a first run: register a repository,
start `/guided-issue`, answer its stops, and check, stop or undo the run.

**What has been tested:** this path has been run live on v1.135.0 up to PR creation, in one
session. The merge and a resumed run have not been shown.

## Documentation

The [docs index](docs/README.md) lists every page. These are the ones to start with.

### Use cw

- [Installing cw](docs/INSTALL.md): install, upgrade, roll back and troubleshoot
- [Work one issue](docs/work-one-issue.md): the guided path, step by step
- [Recipes](docs/recipes.md): files, commands, recovery and rollback for each path
- [Command reference](docs/command-reference.md): every command, skill and ticket status
- `cw guide`: the operator guide for your installed version

### Run a queue

- [Dispatch runbook](docs/dispatch-runbook.md): running a queue in detail
- [Operator channel](docs/operator-channel.md) and [PR channel](docs/pr-channel.md):
  notifications for an operator session
- [Configuration reference](config/CONFIG_REFERENCE.md): every setting
- [Session disposition](docs/session-disposition.md): reading how a session ended

### Develop and release cw

- [Contributing](CONTRIBUTING.md): from a checkout to a pull request
- [Architecture](ARCHITECTURE.md) and [decision records](docs/adr/README.md)
- [How cw splits a ticket](docs/how-cw-splits-a-ticket.md): stages, handover and gates

### Agent-facing contracts

[Files written for agents](docs/README.md#agent-facing-contracts). You do not need them.

### Records

[Audits, rehearsals and old plans](docs/README.md#records): history, not instructions.

## License

This is free and unencumbered software released into the public domain. See
[UNLICENSE](LICENSE).
