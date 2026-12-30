# Command inventory, 2026-12 (RFC 0026 S2)

RFC 0026 S2 asks which commands the documentation names that cw does not have,
who calls each command, and what local use looks like, before anyone proposes
removing something. This is that inventory. It changes no product behavior and
corrects no document: corrections belong to A3
([#4425](https://github.com/mattwwarren/claude-workspace/issues/4425)).

Results in brief:

- `cw start`, `cw bg`, `cw resume`, `cw done` and `cw watch` are still missing
  from the installed command tree. README no longer names them. Outside comments
  and docstrings, three other files still print or document `cw start`, and
  `CLAUDE.md` describes completion for `start` and `resume`. Comments and
  docstrings under `src/cw` still name `cw start` and `cw done`.
- The scan found further stale references in the packaged commands and the
  operator guides, and packaged commands that depend on files cw does not
  package.
- Nothing here is recommended for removal. The usage window is about one day on
  one host, which cannot show that a command is unused.

## Scope and versions

- cw 1.132.1, installed as a wheel. Its tree has 199 command paths below the
  root, 166 of them leaves. The install commit, `2481885b`, was recorded while
  planning this ticket and was not checked again.
- Documents and source: the repository at `c0023188`. They are newer than the
  installed wheel, so a reference to a command added in between would show up as
  missing.
- README before cleanup: commit `0346dec5`, the one the RFC audited.
- Local tools: Claude Code 2.1.354 and codex-cli 0.179.0. OpenCode is not
  installed.
- The wheel packages 12 skills and 24 commands.

## Privacy

This file holds public command names, packaged skill names, versions, dates and
aggregate counts. The usage reader prints a command only when the command tree
has it (or it is one of the five retired names). Any other word is counted as
unrecognized and is not shown. No transcript text, client, repository, ticket,
path or session id from the sampled data appears here.

## Reproduction

Run the script with the interpreter of the installed tool, so references are
compared with the installed tree. `uv run python` compares them with the source
tree instead. The output says which was used.

```bash
<cw-venv>/bin/python scripts/inventory_cw_usage.py docs
<cw-venv>/bin/python scripts/inventory_cw_usage.py callers
<cw-venv>/bin/python scripts/inventory_cw_usage.py usage \
  --until 2026-12-22T00:48:00Z
```

`<cw-venv>` is the directory of the installed tool's virtual environment. The
`--until` time is before this inventory was implemented, so its own probing is
not counted. Transcripts expire, so the usage figures cannot be rebuilt once
the files are gone.

Some findings come from reading, not from the script:

- `CLAUDE.md` describes completion without writing `cw`:
  `grep -n -A8 '^Completions provide' CLAUDE.md`.
- The wrong `/post-review` description: compare
  `grep -n '/post-review' README.md` with
  `head -3 .claude/commands/post-review.md`.
- README at the audited commit:
  `git show 0346dec5:README.md | grep -nE 'cw (start|bg|resume|done|watch)'`.
  The line numbers below were recorded while planning this ticket and were not
  checked again.
- Callers that pass the command through a variable (see
  [Callers](#callers)).
- Comments and docstrings, which the script does not read:
  `git grep -nE 'cw (start|bg|resume|done|watch)' -- src`.
- Callers of the slash commands, which the script does not scan:
  `git grep -nE '/(post-review|session-done|review-sweep|orchestrate-phase)'`.

## Documents compared with the command tree

`docs` reads fenced code and inline code spans in 120 files: README (1), the
markdown files README links (11), the ADR directory it links (27), the packaged
commands, agents and skills (60), and the other top-level docs with `CLAUDE.md`
and `AGENTS.md` (21). The last group is not reachable from README and is
scanned because it holds known stale references. `docs/rfcs`, `docs/spikes` and
`docs/superpowers` are historical and are not scanned. Two sources that are not
markdown, `src/cw/cli/maintenance.py` and `scripts/install.sh`, are covered by
`callers`.

It checked 2,946 `cw` mentions and reported:

- 71 mentions of a command the tree does not have. Most are prose inside a code
  block ("cw did not arm auto-merge"), truncated rule text or historical ADRs.
  The ones that hold up are classified below.
- 8 unknown long options. Three are one real error, `record-round --kind`,
  classified below. The rest are options of a neighboring command or of a
  subcommand one level down, or a note that an option was removed.
- 112 slash-command mentions outside the bundle. Of these, 29 are `/ship-it`,
  which README documents as project-scoped. Many of the rest are URL paths,
  file paths or Claude Code built-ins.
- 7 references to a script under `~/.claude/scripts` that the wheel does not
  install.
- No broken relative link in README.

### The five missing commands

- At `0346dec5`: README named `cw watch` (lines 50, 77 and 105) and `cw done`
  (lines 54 and 80) in Getting Started and the daily workflow, and listed
  `start`, `bg`, `resume`, `done` and `watch` in a command table (lines
  137-143).
- At HEAD: README names none of them, after `a5b5a160`
  ([#4428](https://github.com/mattwwarren/claude-workspace/pull/4428)). The
  installed tree has none of the five (`retired_and_missing` in the `docs`
  output).
- What is left names `start` and `resume`:
  - `src/cw/cli/maintenance.py:522` prints `cw start <name>` as the next step
    after `cw init`. `tests/test_cli_surface_conventions.py` exempts that
    mention (`_MENTION_EXEMPT`) and says to delete the exemption when it is
    fixed.
  - `scripts/install.sh:34` tells a new user to run `cw start <client>`.
  - `config/CONFIG_REFERENCE.md:2987-2988` lists `cw start` as an operator
    command that reconciles.
  - `CLAUDE.md:325-326` describes completion for `start` and `resume`.
  - `src/cw/models/client.py:831` says the surface was removed. That is correct
    and needs no change.

### Comments and docstrings

Neither `docs` nor `callers` reads Python comments or docstrings, so nothing
above or below counts them. A single-line search of `src` finds these, and can
miss a name that wraps onto a second line:

- `cw start` described as a command that still runs, mostly as an operator
  command that reconciles:
  - `src/cw/dispatch/gating/usage_limit.py:120`
  - `src/cw/dispatch_state.py:638`
  - `src/cw/reconcile/core.py:117`, `:129` and `:242`
  - `src/cw/reconcile/dirty_checks.py:113`
  - `src/cw/reconcile/gate_plan_probes.py:48`
  - `src/cw/reconcile/prepasses.py:169` and `:207`
  - `src/cw/reconcile/review_recipes/core.py:19`, `:32`, `:185`, `:529` and
    `:543`
  - `src/cw/reconcile/roster_skip_streak.py:24`
  - `src/cw/worktree/_lifecycle.py:129` and `:316`
  - `src/cw/worktree/_tick_fetch.py:26`
- `cw done` described the same way: `src/cw/reconcile/leaked_workers.py:4`.
- `src/cw/_config_migrate.py:172` and `src/cw/models/client.py:242` mention the
  retired surface as history and need no change.
- `cw bg`, `cw resume` and `cw watch`: none found.

These are a known gap with no owner. #4425 covers README and guides.

## Usage

Counts are attempted calls, from tool calls recorded in transcripts. "Errored"
means that the whole Bash call returned an error. A call can hold several
commands, so it does not say that the cw command failed. "Sessions" counts
transcript files that contain the command, the RFC's "once per file" unit.

### Claude Code

- Window: 2026-12-21T00:27Z to 2026-12-22T00:47Z.
- Coverage: 593 transcript files with a record in the window, 92,932 records,
  8,203 Bash calls. One call could not be parsed. No line was malformed.
- 2,639 cw invocations of 96 known command paths. 77 were in a Bash call that
  errored.
- By place, using the working directory of each record. A worker is a session
  in a cw dispatch worktree:
  - worker: 1,988 invocations.
  - main session elsewhere: 589.
  - subagent of a worker: 48.
  - other subagent: 14.
- Most used inside workers: `review workspace record-document` 251,
  `review workspace reconcile` 248, `event record` 214, `result emit` 189,
  `ticket snapshot` 97.
- Most used in main sessions: `dev-queue show` 137, `dev-queue requeue` 61,
  `dev-queue tasks` 60, `dev-queue add` 35, `review constrain` 28,
  `session result` 28.
- Wrappers: 35 under `timeout`, 22 inside `$(...)`, 7 under `uv run`, 2 in a
  nested shell, 1 by absolute path and 1 under `time`. The other 2,571 were
  direct. The earlier sample's rule, a command at the start or after a
  separator, misses the wrapped ones.
- The five missing commands: no call.
- Unknown subcommands: 3 under `lane`, 2 under `config concurrency`, 1 each
  under `dev-queue usage-limit` and `operator-channel`, and 1 at the top level.
  Four more had a shell variable as the command name. By hand, the `lane` ones
  were `cw lane list`, where the command is `cw lane ls`, and the
  `config concurrency` ones were `show`, where it is `get`. No document names
  either wrong form, so these are guesses by agents.
- Packaged skills started through the Skill tool: `prep-pr` 17,
  `cw-orchestration` 4, `review` 3, `orchestrate-sprint` 2,
  `sprint-buildout` 2, `cw-smoke-test` 1, `harden-ticket` 1. Seven more calls
  were to skills cw does not package.
- Packaged commands typed as a prompt: `auto-dev-review` 67,
  `auto-dev-plan` 40, `auto-dev-impl` 19, `auto-dev-finalize` 18. The prompt
  history file holds the same four counts, so do not add them together.

### Other sources

- Codex: 5 rollout files, 689 records, 2026-12-21T02:37Z to 20:47Z. 65 shell
  commands were extracted from the script bodies that codex records and 8 calls
  could not be read. No cw command was found. Extraction is best effort.
- Codex prompt history: 10 records, no packaged command or skill.
- Interactive shell history: one file, no cw command. It has no timestamps, so
  the window does not apply to it.
- Host services and hooks: no systemd user unit and no launchd agent. The codex
  hooks file names no cw command. The Claude settings files name cw commands,
  but the scan does not separate a hook from a permission rule or a note, so it
  is not evidence of a caller. A crontab is not read by the script.

### Not covered

- OpenCode is not installed on this host, so there is nothing to sample.
- cw's event inbox records effects such as a requeue, not which command ran, so
  it is not counted as usage.
- 122 Bash calls name a cw command without a detected call. A sample of them
  was mostly searches, commit messages and file bodies, with one real gap: a
  gate script kept in a heredoc and run later, which calls
  `cw resolve-installed`. That command is undercounted.
- Script files that call cw internally, python heredocs and other hosts.

### The RFC's earlier sample

`docs/roadmap-2.0.md` reports 23 Claude session files from August 24 to
December 13: 19 used `dev-queue tasks`, 16 `add`, 14 `requeue` and 11
`approve`. Those files are not on this host, so the sample is cited here and not
re-derived. In this window the same commands appear in 7, 5, 5 and 2 files. The
two samples cover different kinds of session and should not be compared as a
trend.

## Callers

`callers` lists the places it can see that name or launch a command. The kind comes
from the file, first match wins, and the exact patterns are printed under
`kind_rules`:

- skill: everything under `.claude`, including its scripts, except the nested
  checkouts in `.claude/worktrees/`.
- hook: `src/cw/spawn_hooks.py` and `.pre-commit-config.yaml`.
- ci: `.github`.
- service: the watchdog, the dispatch supervisor, onboarding, the orchestrator
  launcher and the example MCP configurations.
- recovery: the dispatch, review-recovery and session-disposition runbooks,
  `src/cw/reconcile`, `src/cw/dev_queue`, and any next step built with
  `dev_queue_command`.
- docs: other top-level markdown.
- source: all other code in `src/cw` and `scripts`.

`tests/`, `CHANGELOG.md`, the historical docs, and Python comments and
docstrings are left out. The scan reads argv lists, including those whose first
element is a variable that holds the cw path, the argument lists given to
`run_cw_cli`, MCP server entries, and systemd and launchd templates. A mention in a
message counts as a caller, so read this as "something points here".

Checked by hand:

- Three argv lists take the command from a parameter. The follow-up skill's
  reader runs `session show` and `session list`. One is `dev_queue_command`
  itself, whose callers the script resolves. One is the body of `run_cw_cli`,
  whose literal call sites the script reads: `review check-approval`,
  `review converge config` and `review converge verify-tip` in
  `finalize_gates.py`, `dev-queue adopted-prs` in `finalize_merge_gate.py`, and
  `review debt file`, `review signoff render` and `review debt link-pr` in
  `finalize_review_artifacts.py`.
- The script does not see one indirect caller.
  `src/cw/stage_verification/finalize_delta_confirm.py` is handed `run_cw_cli`
  and runs `review converge confirm-job delta` and `review converge verify-tip`
  with it.
- `guard-git-stash`, `guard-hook-install` and `guard-host-kill` are worker hooks
  (`src/cw/spawn_hooks.py:179-185`). The script lists them as source because the
  hook file refers to them by constant.

Commands that a service, hook or CI job starts, and that session counts
therefore cannot measure:

- service: `watchdog tick`, `dev-queue serve`, `orchestrate watch`,
  `operator-channel proxy`, `pr-channel proxy`, `queue-channel proxy`, and
  `schema list`, which `cw init` runs.
- hook: `signal-stop`, `agent-spawn-pre`, `background-tool-guard-pre`, the five
  `guard-*` commands, and `orchestrate status`, a SessionStart hook that
  `cw init` installs in the workspace settings (`src/cw/onboarding.py:124`).
- ci: `doctor`, `guide`, `skills install`.

The `callers` output also files some text under these kinds that starts
nothing: `queue-channel serve` under service is advice printed for a person to
run (`src/cw/orchestrator_session.py:196-198`), `init` under service is its own
messages, and `init` under ci is release-note text
(`.github/workflows/release.yml:33`).

Three leaf commands have no reference at all: `focus show`,
`orchestrate parent` and `review workspace recover`. Twelve are named only in
documents.

## Classification

The classes are the RFC's: correct the docs, retain, investigate, remove with
migration. No entry has the last class, so none needs a replacement,
compatibility note and migration test. "Attempted calls" is the count in the
Claude window above.

### `cw start`

- Where: `src/cw/cli/maintenance.py:522`, `scripts/install.sh:34`,
  `config/CONFIG_REFERENCE.md:2987-2988`, `CLAUDE.md:325`, and the comments and
  docstrings listed above.
- Attempted calls: 0.
- Callers: source and docs only, all of them text shown to a reader.
- Working path: `cw orchestrator-start` starts an orchestrator session.
  `cw dev-queue add` followed by `cw dev-queue run` starts work on a ticket.
- Undocumented dependency: a test pins the `cw init` hint and an exemption
  covers it.
- Class: correct the docs
- Owner: #4425. Its title covers README and guides, so the hint in
  `maintenance.py` and the one in `install.sh` need to be picked up explicitly.

### `cw bg`

- Where: no reference left in the scanned files.
- Attempted calls: 0.
- Callers: none.
- Working path: workers are started by the dispatcher.
- Undocumented dependency: none found.
- Class: correct the docs
- Owner: done in #4428. Nothing left to do.

### `cw resume`

- Where: `CLAUDE.md:326`, which describes completing session names for it.
- Attempted calls: 0.
- Callers: none.
- Working path: `cw dev-queue requeue` returns a parked ticket to the queue.
- Undocumented dependency: none found.
- Class: correct the docs
- Owner: #4425, by explicit pickup because `CLAUDE.md` is not a guide.

### `cw done`

- Where: no reference left in the scanned files. One docstring still names it,
  `src/cw/reconcile/leaked_workers.py:4`.
- Attempted calls: 0.
- Callers: none.
- Working path: `cw spawn close` closes a worker session.
- Undocumented dependency: none found.
- Class: correct the docs
- Owner: the documents were done in #4428. The docstring is unassigned.

### `cw watch`

- Where: no reference left in the scanned files.
- Attempted calls: 0.
- Callers: none.
- Working path: `cw orchestrate watch` for attention events, `cw queue peek` for
  running sessions, `cw status` for a glance.
- Undocumented dependency: none found.
- Class: correct the docs
- Owner: done in #4428. Nothing left to do.

### `cw daemon`

- Where: `.claude/commands/queue-issues.md:149` (packaged) checks for a running
  `cw daemon` and says to start it. `docs/MIGRATION-0.x-to-1.0.md:43-45` calls
  it a deprecated shim that still exists.
- Attempted calls: 0.
- Callers: skill and docs.
- Working path: `cw dev-queue serve`, or one `cw dev-queue run`.
- Undocumented dependency: the check can never succeed, so the skill always
  reports that nothing is running, even while a dispatch loop is.
- Class: correct the docs
- Owner: #4425, by explicit pickup because one file is a packaged command and
  the other is not linked from README.

### `cw queue-peek`

- Where: `.claude/commands/auto-dev.md:1543` (packaged).
- Attempted calls: 0. The real command, `cw queue peek`, has 6.
- Callers: skill. ADR 0014 also uses the old spelling and is historical.
- Working path: `cw queue peek`.
- Undocumented dependency: none found.
- Class: correct the docs
- Owner: #4425, by explicit pickup.

### `cw spawn create`

- Where: `config/CONFIG_REFERENCE.md:489`, which speaks of a `cw spawn create`
  prompt. `cw spawn` has no `create` subcommand.
- Attempted calls: 0.
- Callers: docs only.
- Working path: `cw spawn --client <name> --worktree <path> --prompt-file <file>`.
- Undocumented dependency: none found.
- Class: correct the docs
- Owner: #4425.

### `cw dispatch`

- Where: `.claude/commands/auto-dev.md:1792` and
  `.claude/commands/auto-dev-intake-appendix.md:311` (packaged).
- Attempted calls: 0.
- Callers: skill. Both sentences describe who writes a file, not a step to run.
- Working path: `cw dev-queue run` or `cw dev-queue serve`.
- Undocumented dependency: none found.
- Class: correct the docs
- Owner: #4425, by explicit pickup.

### `cw agent-spawn-post`

- Where: `docs/session-disposition.md:469` describes it as a live hook.
- Attempted calls: 0.
- Callers: recovery runbook only. `src/cw/spawn_hooks.py` installs
  `cw agent-spawn-pre` and no post hook.
- Working path: the stop hook, `cw signal-stop`, now clears the counter.
- Undocumented dependency: an operator reading a stuck counter is told to expect
  a decrement that does not happen.
- Class: correct the docs
- Owner: #4425.

### `cw plan approve`

- Where: `docs/dispatch-runbook.md:1683`.
- Attempted calls: 0. The real command, `cw dev-queue approve`, has 17.
- Callers: recovery runbook only.
- Working path: `cw dev-queue approve`.
- Undocumented dependency: none found.
- Class: correct the docs
- Owner: #4425.

### `cw reconcile --apply`

- Where: `ARCHITECTURE.md:84` and `ARCHITECTURE.md:477`, as an operator command
  that authorizes a reap. ADRs 0006 and 0007 also name it and are historical.
- Attempted calls: 0.
- Callers: docs only.
- Working path: `cw doctor --reap`, which both sentences already name first.
- Undocumented dependency: none found.
- Class: correct the docs
- Owner: #4425, by explicit pickup because `ARCHITECTURE.md` is a reference, not
  a guide.

### `cw usage flow`

- Where: `docs/headless-contract.md:215` and `docs/dispatch-runbook.md:5316`.
- Attempted calls: 0. The real command, `cw usage-report`, has 2.
- Callers: docs and recovery runbook.
- Working path: `cw usage-report --flow`.
- Undocumented dependency: none found.
- Class: correct the docs
- Owner: #4425.

### `cw review converge record-round --kind`

- Where: `.claude/commands/auto-dev-review.md:732-733`,
  `.claude/commands/auto-dev-review-appendix.md:63` and
  `.claude/commands/auto-dev.md:157` (packaged).
- Attempted calls: not measured, because the script counts commands and not
  options.
- Callers: skill. The text says to record a confirm round with
  `--kind confirm`.
- Working path: `cw review converge record-round <path>` with `kind` as a field
  of the payload. The command has no `--kind` option.
- Undocumented dependency: a worker that types the option as written gets a
  usage error.
- Class: correct the docs
- Owner: #4425, by explicit pickup because these are packaged commands.

### `/post-review` description

- Where: `README.md:302` says "Post-merge cleanup and debt filing". The command
  posts a pull request review with inline comments.
- Attempted calls: 0 through the Skill tool or a typed prompt.
- Callers, by hand: `README.md:302` advertises it. No skill, hook, CI, service
  or recovery caller found.
- Working path: the command itself. Only its description is wrong.
- Undocumented dependency: someone following README could post a review by
  mistake.
- Class: correct the docs
- Owner: #4425.

### `cw run-claude` and `cw pane-exited`

- Where: `docs/cleanup.md:15` and `docs/cleanup.md:47-49`, plus ADRs 0000 and
  0003.
- Attempted calls: 0.
- Callers: none.
- Working path: not needed. These are records that the commands were deleted.
- Undocumented dependency: none found.
- Class: retain
- Owner: none needed.

### `cw dev-queue plan`

- Where: `README.md:166`, `src/cw/plan.py`. It spawns `/orchestrate-plan`, which
  the wheel does not package and this host does not have.
- Attempted calls: 0.
- Callers: skill (`queue-issues`), recovery runbook and docs.
- Working path: not established. A fresh install has no skill for the spawned
  session to run.
- Undocumented dependency: `/orchestrate-plan` must be supplied by the user, and
  README does not say so.
- Class: investigate
- Owner: unassigned. #4425 should not teach it until someone decides whether to
  package the skill or document the requirement.

### `/session-done`

- Where: `.claude/commands/session-done.md:90-98` (packaged).
- Attempted calls: 0 through the Skill tool or a typed prompt.
- Callers, by hand: none found. README does not name it.
- Working path: not established for a fresh install.
- Undocumented dependency: it runs `session_complete.py`,
  `generate_handoff.py` and `sync_github_issue.py`, and points to
  `/start-issue`, `/start-phase` and `/plan-to-issues`. The wheel packages none
  of them. On this host the first two scripts come from elsewhere and the third
  is absent.
- Class: investigate
- Owner: unassigned. #2131 listed `/session-done` among the names to remove from
  the docs, yet the command is still packaged.

### `/review-sweep`

- Where: `.claude/commands/review-sweep.md:20` and
  `.claude/commands/review-sweep.md:259` (packaged).
- Attempted calls: 0 through the Skill tool or a typed prompt.
- Callers, by hand: `README.md:297` advertises it, and the command file shows a
  `/ralph-loop` invocation of it (`.claude/commands/review-sweep.md:279`). No
  hook, CI, service or recovery caller found.
- Working path: not established for a fresh install, because its first step
  runs the missing script.
- Undocumented dependency: `review_sweep.py`, which the wheel does not package.
  On this host it comes from elsewhere.
- Class: investigate
- Owner: unassigned.

### `/orchestrate-phase` and packaged agents that name absent commands

- Where: `.claude/commands/orchestrate-phase.md:62` and
  `.claude/commands/orchestrate-phase.md:102-104` name `/review-standard`,
  `/plan-to-issues` and `/start-issue`. Packaged agents name
  `/feature-parallel`, `/debug-start`, `/debug-end` and `/verify`.
- Attempted calls: 0 for `/orchestrate-phase`. The absent ones are not packaged,
  so the script would not report them.
- Callers, by hand, of `/orchestrate-phase`: `README.md:316` and
  `.claude/commands/install-cw.md:78` advertise it. No hook, CI, service or
  recovery caller found.
- Working path: `/review` for the review step. Not established for the others.
- Undocumented dependency: every command named above.
- Class: investigate
- Owner: unassigned.

### Rare recovery commands

- Which: `dev-queue recover-red-pr`, `dev-queue recover-plan-scope-drift`,
  `dev-queue unblock`, `dev-queue drain`, `migrate-sessions`,
  `upgrade-workers`.
- Attempted calls: `dev-queue recover-red-pr` 4, the others 0.
- Callers: the four `dev-queue` commands are named by skills and by recovery
  paths, including the next step cw prints for a parked ticket.
  `migrate-sessions` is named by the dispatch runbook and by two source files.
  `upgrade-workers` is named by README, the packaged guide and
  `src/cw/cli/maintenance.py`.
- Working path: the commands themselves. They were not run for this inventory.
- Undocumented dependency: none found.
- Class: retain
- Owner: none needed. Low use is expected for recovery, so these counts must not
  be used to retire them.

### `review workspace recover`

- Where: `src/cw/cli/review/workspace.py:244`. Nothing names it, including the
  documents.
- Attempted calls: 0.
- Callers: none.
- Working path: the command itself, which recovers an interrupted archive or
  staging promotion. It was not run for this inventory.
- Undocumented dependency: it is a recovery command that an operator could find
  only through `--help`.
- Class: investigate
- Owner: unassigned. The open question is where to document it, not whether to
  remove it.

### `focus show` and `orchestrate parent`

- Where: the command tree only.
- Attempted calls: 0.
- Callers: none.
- Working path: the commands themselves. They were not run for this inventory.
- Undocumented dependency: none found.
- Class: investigate
- Owner: unassigned. Sample other hosts before drawing a conclusion.

## Cross-references

- [#2126](https://github.com/mattwwarren/claude-workspace/issues/2126), the epic
  that removed the interactive commands, is still open although its three
  children are checked off.
- [#2131](https://github.com/mattwwarren/claude-workspace/issues/2131), its docs
  ticket, is closed. Its acceptance search covered README, `CLAUDE.md`, `docs/`
  and the packaged skills and commands, so it did not look at `src/`,
  `scripts/` or `config/`. It searched for `cw start` and `cw resume` with the
  `cw`, which `CLAUDE.md:325-326` does not have.
- [#4023](https://github.com/mattwwarren/claude-workspace/issues/4023) owns the
  stage diagram, which this inventory does not cover.
- [#4425](https://github.com/mattwwarren/claude-workspace/issues/4425) (A3) owns
  the corrections. The entries marked "explicit pickup" are outside README and
  the guides it links.
- [#4417](https://github.com/mattwwarren/claude-workspace/issues/4417) (S1) owns
  the harness capability audit, including OpenCode.
