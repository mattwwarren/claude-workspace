# Recipes

Each recipe lists its files, the settings that take effect, the output to expect, and how
to stop, recover and undo it. `demo`, `mature` and `123` are example names.

- [One issue (guided)](#one-issue-guided): you watch each step. No dispatcher runs.
- [Managed queue (agent-issued ticks)](#managed-queue-agent-issued-ticks): your operator
  session starts work one tick at a time.
- [Connected dispatcher](#connected-dispatcher): a supervised loop keeps work running.
- [Mixed clients and automation](#mixed-clients-and-automation): different settings for
  different repositories.
- [Harness differences](#harness-differences): what was checked on Claude Code, Codex and
  OpenCode.

Three rules apply to all of them:

- You choose per client. A client is one repository registered with cw.
- One dispatcher serves a state directory, whichever clients it works on.
- Changing how work starts never changes who merges.

## One issue (guided)

You run `/guided-issue 123` in your own Claude Code session. It has been run live on
v1.135.0 up to PR creation, in one session. The merge and a resumed run have not been
shown.

### Minimal files

One command writes both files:

```bash
cw init demo --path /path/to/demo --branch main --no-auto-merge --no-onboarding
```

`~/.config/cw/clients.yaml`:

```yaml
clients:
  demo:
    workspace_path: /path/to/demo
    default_branch: main
```

`/path/to/demo/.claude/project-config.yaml`:

```yaml
pr:
  auto_merge: false
```

Commit `project-config.yaml` so the setting is also on the base branch.

### Effective overrides

```bash
cw config show
cat /path/to/demo/.claude/project-config.yaml
```

- **Merge setting.** cw reads the config in the main checkout and the one committed on
  the pull request's base branch. If either says `false`, cw does not arm auto-merge. If
  neither file has the `pr.auto_merge` key, arming is allowed.
- **This run.** `/guided-issue` also marks its branch so that cw withholds auto-merge
  there, even where the repository allows it.
- **Repository permissions.** These are separate from cw. Check branch protection,
  rulesets and who can push:

  ```bash
  gh api repos/{owner}/{repo}/branches/main/protection
  gh api repos/{owner}/{repo}/rules/branches/main
  ```

  A 404 from the first command does not prove that the branch is unprotected. It does not
  report rulesets, and a token without admin rights can also get a 404. Confirm in the
  repository settings.

### Expected output

`cw init` prints:

```text
Added client 'demo' to configuration.
Merge setting:
  wrote /path/to/demo/.claude/project-config.yaml: pr.auto_merge: false (a human merges)
```

Once the ticket has a worktree, `cw guided status 123 -c demo` prints this before any
phase is recorded:

```json
{
  "branch": "dev/123",
  "base": "main",
  "local_tip": "<sha>",
  "origin_tip": null,
  "unpushed": 0,
  "impl_trailer": false,
  "pr": null,
  "cw_files": [],
  "recorded": {
    "intake": null,
    "plan": null,
    "implement": null,
    "review": null,
    "finalize": null
  },
  "result": null,
  "unreviewed_commits": 0,
  "next": "intake"
}
```

`next` names the phase to run. It is `worktree` when the ticket has no worktree yet.

`base` comes from `origin/HEAD`. When that is unset (for example after `git init` and
`git remote add`), cw uses the client's `default_branch` if `clients.yaml` sets it and
origin has that branch. Otherwise run `git remote set-head origin --auto`. Without
`-c`, `switch-check` reads only `origin/HEAD`.

### Stop

Answer anything other than a clear go, or close the session. Nothing continues in the
background.

### Recovery

1. Run `cw guided status 123 -c demo` and read `next`.
2. Enter `/guided-issue 123` again.

The guided push and comment steps skip what already happened. That is tested against
fakes and has not been shown live.

Claude Code may remove a worktree it created when you exit. Commits and the pull request
stay, but the ignored `.cw/` files are lost and the run starts again at Intake.

### Rollback

1. Close the pull request and delete the branch, if the run got that far:

   ```bash
   gh pr close <number> --delete-branch
   ```

2. If you applied automation after a guided run, preview the undo and then run it:

   ```bash
   cw guided undo 123 -c demo --dry-run
   cw guided undo 123 -c demo
   ```

3. To remove the client, preview that and then run it:

   ```bash
   cw init demo --remove --dry-run
   cw init demo --remove
   ```

   **This deletes the `pr.auto_merge: false` file that setup wrote, and a missing key
   allows arming again.** To keep merging with a person, restore the file afterwards and
   commit it.

## Managed queue (agent-issued ticks)

Your operator session adds tickets and runs one dispatch tick at a time. Between ticks,
nothing new is claimed.

### Minimal files

Start from the two files in [One issue](#one-issue-guided). Then add a limit in
`~/.claude-workspace/orchestrator.yaml`:

```yaml
per_client_ceiling:
  demo: 1
```

Workers also need the packaged skills and commands. `cw skills install` copies them.

**Worker permissions.** Your own Claude settings decide what a background worker may run.
See [Worker permissions](INSTALL.md#worker-permissions). Granting `Bash(cw:*)` is
optional. Without it, a worker may be denied `cw` calls.

### Effective overrides

```bash
cw config concurrency get -c demo
cw config stops -c demo
cw lane ls demo
```

The first command ends with:

```text
Client demo configured ceiling: 1 (source: declared)
```

- `source: override` means a runtime override is in effect. It wins over the file. Set one
  with `cw config concurrency set ceiling=2 -c demo` and remove it with
  `cw config concurrency clear ceiling -c demo`.
- `--max-parallel` applies to one `run` only.
- A lane's `max_parallel` and the host session budget can lower the number further.

With no stops set, `cw config stops -c demo` includes:

```text
before implementation: none (default)
before review: none (default)
```

### Expected output

```bash
cw dev-queue add 123 -c demo
cw dev-queue tasks -c demo
cw dev-queue run --once -c demo --max-parallel 1
cw dev-queue wait 123 -c demo --timeout 30
```

`add` starts with this line:

```text
Enqueued 123 -> demo (priority=0)
```

A tick that starts one worker prints:

```text
demo: spawned=1 cap_full=0 lane_cap_blocked=0
```

`wait` exits 124 when the time runs out while the ticket is still in progress. Each stage
needs its own tick, so run `run --once` again after a stage finishes.

One tick does all of this:

- It claims pending work for `demo` up to the limit and can start workers. The limit does
  not choose which ticket runs.
- It consumes finished results for **every** client.
- It starts recorded fix workers for **every** client. `-c` and paused lanes do not stop
  them, and they can push.
- It reads pull request state, reconciles sessions and runs any enabled review recipes,
  which can also push.
- It fast-forwards your local main branch when that is safe. Pass `--no-auto-ff` to
  prevent that.

One lock covers the whole state directory, including a single `--once` tick. A second
launch fails and names the process that holds the lock. A loop started without `-c`
serves every client. Never use `--force` to run two loops.

`cw dev-queue run -c demo` without `--once` keeps claiming work until its process ends.
What happens to it when your session exits has not been tested on any harness, so use
ticks.

### Stop

- Issue no more ticks. A worker that is already running finishes its stage.
- `cw lane pause demo default` stops new claims in that lane. It does not stop recorded
  fix workers.
- `cw dev-queue cancel 123 -c demo` cancels the ticket and stops its worker.

### Recovery

Read the recorded result first:

```bash
cw dev-queue wait 123 -c demo --timeout 30
cw dev-queue show 123 -c demo
```

To route a finished result without claiming new work, follow
[When the operating session exits](dispatch-runbook.md#when-the-operating-session-exits).

### Rollback

1. Stop the ticket with `cw dev-queue cancel 123 -c demo`. To delete its queue row
   afterwards, run `cw dev-queue remove 123 -c demo --all`. `remove` alone does not stop
   a running worker.
2. Resume any lane you paused: `cw lane resume demo default`.
3. Clear a runtime override: `cw config concurrency clear ceiling -c demo`.
4. Restore the previous `orchestrator.yaml`.
5. Work the next issue with `/guided-issue`.

## Connected dispatcher

A supervised dispatcher keeps claiming work until you stop it. Two local servers can
carry queue and pull request events to your operator session.

### Minimal files

Keep the files from [Managed queue](#managed-queue-agent-issued-ticks), including the
ceiling of 1. In the repository's `.mcp.json`, add the entries from
[`cw-operator-events`](../config/cw-operator-events.mcp.json.example),
[`cw-queue-events`](../config/cw-queue-events.mcp.json.example) and
[`cw-pr-events`](../config/cw-pr-events.mcp.json.example):

```json
{
  "mcpServers": {
    "cw-operator": {
      "command": "cw",
      "args": ["operator-channel", "proxy", "--client-id", "demo"],
      "env": {"CW_OPERATOR_EVENTS_BASE_URL": "http://127.0.0.1:8789"}
    },
    "cw-queue-events": {
      "command": "cw",
      "args": ["queue-channel", "proxy", "--client-id", "demo"],
      "env": {"CW_QUEUE_EVENTS_BASE_URL": "http://127.0.0.1:8789"}
    },
    "cw-pr-events": {
      "command": "cw",
      "args": ["pr-channel", "proxy", "--client-id", "demo"],
      "env": {"CW_PR_EVENTS_BASE_URL": "http://127.0.0.1:8788"}
    }
  }
}
```

Set `CW_PR_EVENTS_HMAC_SECRET` in the environment of `cw up`. Without it,
the server answers unsigned posts with 401. [PR channel](pr-channel.md) describes the
sender.

Run the dispatcher and both servers in one tmux window:

```bash
cw up -c demo
```

To run them separately, for example with a server on another port, use one window for
each of `cw queue-channel serve`, `cw pr-channel serve` and
`cw dev-queue serve --supervised -c demo`. The
[runbook](dispatch-runbook.md#running-everything-cw-up-4358) describes what `cw up`
restarts and when it refuses to start.

A supervisor scoped with `-c <client>` blocks ticks for another client on the same state
directory; drop `-c` to serve more than one queued client.

### Effective overrides

The same settings apply as for the [managed queue](#managed-queue-agent-issued-ticks).
Adding servers does not need a higher limit. Raise the ceiling to 2 only after two
independent tickets have gone through and you have checked the machine's capacity.

### Expected output

The dispatcher prints the same line for each tick, prefixed with the server's name:

```text
[dispatch     ] demo: spawned=1 cap_full=0 lane_cap_blocked=0
```

`cw doctor` reports `dispatch-loop-code` as OK when the loop runs the installed code.

**Do not rely on delivery to your session yet.** No path has been tested live:

| Path | Status |
|---|---|
| Queue and attention events to a Claude Code session | untested |
| Channel delivery to a `claude --bg` session | untested, and unconfirmed (#4031) |
| Claude Code plugin monitor | untested |
| `cw orchestrate watch` to Codex or OpenCode | untested |
| Reconnect after a server or session restart | untested |

There is no replay. After any reconnect, read the current state yourself:

```bash
cw dev-queue tasks -c demo
gh pr view <number>
```

A queue acknowledgment means that the message was accepted. It does not mean that an
operator acted on it. The
[delivery matrix](rfc-0026-b4-operator-delivery-2026-12.md#delivery-matrix) lists the
limits of each path.

### Stop

Press Ctrl-C in the `cw up` window, or run `kill -TERM <cw up pid>`. Both stop the
dispatcher and the two servers. Then confirm that the process has exited. By design
`cw up` outlives your session under tmux or `nohup`, so closing the session does not
stop new work.

Workers that are already running are not part of `cw up`. Check them with
`cw dev-queue tasks -c demo`.

### Recovery

1. Start `cw up -c demo` again. If it refuses because a server is already running, follow
   [the runbook's recovery steps](dispatch-runbook.md#running-everything-cw-up-4358).
2. Run `cw doctor`.
3. Read the queue and pull request state again, as above.

`kill -HUP <cw up pid>` asks a running `cw up` to restart both servers now and its
dispatch loop after the current tick. One started with `nohup` ignores that signal.

### Rollback

1. Stop `cw up` and confirm that it exited.
2. Inspect active work with `cw dev-queue tasks -c demo`.
3. Remove the three entries from `.mcp.json`, and disconnect the sender of PR events.
4. Restore the previous ceiling.
5. Go back to [agent-issued ticks](#managed-queue-agent-issued-ticks).

## Mixed clients and automation

One dispatcher can keep an established client moving while a new client stops for you. This
`~/.config/cw/clients.yaml` stops every `demo` ticket before implementation, before review
and before finalize:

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
        impl_gate: manual
        review_gate: manual
        finalize_gate: manual
```

- A supervisor scoped with `-c <client>` blocks ticks for another client on the same state
  directory; drop `-c` to serve more than one queued client.
- Check what applies with `cw config stops -c demo`. Release one stop on one ticket with
  `cw dev-queue approve 123 -c demo`.
- The stops apply to the `default` lane only. Set them on each lane you use.

**Relax the stops after a complete guided run.** The session runs `cw guided offer` and
`cw guided preview`. A person runs `cw guided apply` to save the previewed change, and
`cw guided undo` to restore it.

**Relaxing a stop never changes a merge setting.** There is one known limit: a repair
recipe can arm a pull request that was deliberately left unarmed, where the client allows
auto-merge (#2924). Keep `pr.auto_merge: false` in a repository where a person merges.

**An older cw rejects some of these keys.** Versions below 1.134 reject `finalize_gate` set
directly on a client, though not on a lane as above. Versions below 1.133 also reject
`impl_gate`, `review_gate` and the client key `worktree_setup`. Before you go back, follow
[Roll back to an older version](INSTALL.md#roll-back-to-an-older-version).

## Harness differences

These results come from the [harness audit](rfc-0026-s1-harness-audit-2026-12.md), recorded
on 2026-12-21 with Claude Code 2.1.354 and Codex 0.179.0 on Linux. OpenCode was not
installed. "Declared" means that cw's code states it and the audit did not run it.

| Capability | Claude Code | Codex | OpenCode |
|---|---|---|---|
| Guided path | run live up to PR creation | not supported | not supported |
| Dispatch stages (declared) | plan to finalize | plan to finalize | plan, implement, review |
| Skill folders | `.claude/skills` only | `.agents/skills`, `.codex/skills` | untested |
| Instructions | `CLAUDE.md`, not `AGENTS.md` | `AGENTS.md` from the reviewed branch; a rule that is also in the review extras arrives twice | untested |
| `REVIEW.md` | not read (reported by the model) | not read in any tested lane | untested |
| Permission narrowing | `--disallowed-tools` observed | per-tool MCP narrowing is declared; no per-tool deny was tested | untested; cw declares none |
| Native worktree | starts from the base commit, not your branch | untested | untested |
| Operator exit and notifications | untested | untested | untested |
