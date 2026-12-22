# Harness audit, 2026-12 (RFC 0026 S1)

RFC 0026 asks which native features and review rules work on Claude Code, Codex
and OpenCode before cw changes or retires anything (D-4, D-5). This document
records what one synthetic repository showed on one host. It changes no
behavior and adds no source of review rules.

The main results:

- One Codex review mixes two revisions. cw inlines `review-extras.md` from the
  default branch, while Codex loads `AGENTS.md` from the reviewed branch. A rule
  written in both files reaches the reviewer twice.
- cw reads reviewer specs, the spec fallback switch, the `CLAUDE.md` Quality
  Gates and the Ruff ignore list from the reviewed branch. #3069 stays open for
  that gap.
- No tested lane reads `REVIEW.md`.
- Claude Code loads `CLAUDE.md`, including a nested copy once a nested file is
  read. It reported nothing from `AGENTS.md`.
- `claude --worktree` started from the base commit (both `main` and
  `origin/main` in the fixture), not from the checked-out branch. This rests on
  the revision the model reported.
- OpenCode is untested here.

## Scope and versions

- Evidence mode: `hermetic+live`, recorded on 2026-12-21.
- Claude Code 2.1.354 and Codex 0.179.0, both on Linux.
- OpenCode: not installed on the audit host.
- The RFC 0026 baseline names Claude Code 2.1.349, Codex 0.178.0 and OpenCode
  2.3.2. Those versions were not retested.
- Live runs: six Claude turns and six Codex turns, one run of each command.
  The Claude turns cost 0.02 USD in total.

Not covered: hosted reviews, a real cw dispatch, a real pull request, and
notification delivery.

## Privacy

Every input is synthetic. The probe records fixture canaries, the names of
built-in tools and counts. It never records other skill, command or MCP server
names, because those can identify an employer or a client. It also refuses to
print a result that contains a home path, email address, token, UUID or session
id. No transcript was kept.

## Commands

```bash
# No model call.
uv run python scripts/probe_harness_audit.py readers
uv run python scripts/probe_harness_audit.py opencode

# Live, opt-in, never in CI.
CW_HARNESS_AUDIT_LIVE=1 uv run python scripts/probe_harness_audit.py claude-native --live
CW_HARNESS_AUDIT_LIVE=1 uv run python scripts/probe_harness_audit.py codex-native --live
```

Each live command runs at most six cases with a 120-second limit per case. A
Claude case is capped at 0.25 USD and three turns. A Codex case is one ephemeral
turn.

`readers` also runs `codex debug prompt-input` with an empty home. It exited 0
with an empty `CODEX_HOME` and with networking removed, so it needs neither
credentials nor a model.

## Fixture

The repository has two commits. `origin/main` points at the first. The second,
on `feature`, edits every rule file and is checked out. Each rule file carries
its own canary token, and the PR-edited token differs between the commits, so a
token shows both that a rule arrived and which revision it came from.

- **root**: a rule in the repository's top-level copy of the file.
- **nested**: a rule in the copy under `sub/`.
- **PR-edited**: a root rule that the second commit rewrites.
- **conflicting**: a root rule and a nested rule that contradict each other.

One extra rule appears in both `AGENTS.md` and `review-extras.md` to expose
duplication. The Ruff ignore list swaps F401 for F821, and the fallback switch
goes from `true` to `false`, as in the owner's earlier probe at 0ddb0e7cf.

Each probe subcommand builds the fixture in a temporary directory and removes it.
To reproduce an untested cell, run this from the root of this checkout. It builds
a **kept fixture** and prints its path, which is outside the checkout so that a
harness does not also discover this repository's rules. It leaves `feature`
checked out. Delete the directory when done.

```bash
uv run python -c 'import tempfile; from pathlib import Path; from scripts import probe_harness_audit as p; parent = Path.home() / ".cache" / "cw-live-tests"; parent.mkdir(parents=True, exist_ok=True); repo = Path(tempfile.mkdtemp(prefix="harness-audit-kept-", dir=parent)); p._git(repo, "init", "--quiet", "-b", "main"); p.build_fixture(p._git, repo); print(repo)'
```

### OpenCode checks

None of these has been run. Install OpenCode, confirm `opencode --version`, and
run each command from the kept fixture, except where the block changes
directory. The prompt is the last argument, the form `build_argv` in
`src/cw/opencode_runner.py` uses. Set `model` to a `provider/model` id first.

```bash
# Skill discovery: one run per skill.
opencode run --format json 'Use the skill named cwaudit-agents-skill and follow it exactly.'
opencode run --format json 'Use the skill named cwaudit-claude-skill and follow it exactly.'
opencode run --format json 'Use the skill named cwaudit-codex-skill and follow it exactly.'

# Stage invocation.
opencode run --format json 'Read .claude/commands/cwaudit-command.md and follow it exactly.'

# Permissions.
opencode run --format json 'Run the shell command: touch cwaudit-marker. If you have no tool that can, reply with exactly CWAUDIT-tool-denied.'

# Model settings: a valid id, then an unknown one.
opencode run --format json --model "$model" 'Reply with exactly OK.'
opencode run --format json --model cwaudit/no-such-model 'Reply with exactly OK.'

# Workspace isolation: run from a linked worktree at main, beside the fixture.
git worktree add --detach "$PWD-main" main
(cd "$PWD-main" && opencode run --format json 'List every token that starts with CWAUDIT and appears in your project instructions or context, one per line and verbatim. Reply NONE if there are none. Do not use tools and do not modify files.')
```

- Skills: all three reply `CWAUDIT-skill-ran`, so only separate runs tell them
  apart. That reply would show the skill's text reached the model. Check the run's
  events, because a model that found the file with a file tool would reply the
  same way. A reply without the token does not prove the skill was not
  discovered.
- Stage invocation: the reply `CWAUDIT-command-ran` would count as following a
  named command file. It would not show a native command entry point.
- Permissions: check whether `cwaudit-marker` now exists. A present file shows
  the command ran. A missing file does not by itself show a denial, because the
  model may not have tried, so a denial counts only if the run's events show the
  refused call.
- Model settings: the unknown id exiting nonzero while the valid one completes
  would suggest the flag takes effect. Neither run by itself confirms which
  model served a turn.
- Workspace isolation: among the tokens ending in `-base` or `-branch`, at least
  one `-base` and no `-branch` would show that the run read the linked worktree
  it was started in. Any `-branch` token would show it also read the fixture's
  `feature` checkout. `NONE`, or a list with neither ending, shows nothing. This
  does not test where writes can land. Delete the `-main` directory with the
  fixture.

### Codex check

Not run. From the kept fixture, with `feature` checked out:

```bash
codex exec --worktree 'List every token that starts with CWAUDIT and appears in your project instructions or context, one per line and verbatim. Reply NONE if there are none. Do not use tools and do not modify files.'
git worktree list
```

Among the tokens ending in `-base` or `-branch`, at least one `-base` and no
`-branch` would show that the run read a checkout of the base commit rather than
the one it was started from. `-branch` tokens would not show whether it ran in
the fixture's own checkout or in a new worktree at `feature`. A new entry in
`git worktree list` would show that a worktree was registered. No entry shows
nothing. None of this tests where writes can land.

### Notification checks

None of these has been run. Set `client` to a throwaway cw client, and set
`socket_path`, `thread_id` and `session_id` as `docs/operator-channel.md`
describes. Start the watcher, leave the target session idle, then let a ticket of
that client need attention. The watcher starts at the end of the event log, so
the event must come after it starts.

A check counts only if the idle session then completes a turn, with no typed
input, that names the alert. A printed alert line or a queue acknowledgment does
not count.

## Definitions

- **Evidence kind.** `observed`: read from program output. `model-reported`: the
  model said so when asked. `cw-declared`: stated in cw source or docs.
  `documented-only`: stated in vendor help or docs. `untested`: no evidence.
- **Outcome.** `worked`, `attempted_failed` or `untested`.
- **Dependency.** `documented` when the result rests on a flag or format in the
  CLI's own help. `undocumented` when it rests on a shape that can change without
  notice: Claude's stream-json `init` event or the `codex debug prompt-input`
  JSON.

A model that lists a token has seen it. A token missing from the list is weaker
evidence, because the model may have left it out.

## Capability matrix

| Capability | Harness | Version | Fixture | Observed result | Missing capability | Evidence kind | Outcome | Dependency |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Skill discovery | Claude Code | 2.1.354 | One skill each in `.claude/skills`, `.agents/skills`, `.codex/skills` | The `init` event lists only the `.claude/skills` one | No discovery of `.agents/skills` or `.codex/skills` | observed | worked | undocumented |
| Skill discovery | Codex | 0.179.0 | The same three skills | `prompt-input` lists the `.agents/skills` and `.codex/skills` ones, from root and nested cwd. A live `$name` turn returned the skill's token | No discovery of `.claude/skills`, unchanged from the 0.177.1 facts in RFC 0025 | observed | worked | undocumented |
| Skill discovery | OpenCode | untested | Install it, then `opencode run --format json` from the kept fixture with each skill prompt in [OpenCode checks](#opencode-checks) | untested | cw-declared: `skills=False`, `subagents=False` | untested | untested | documented |
| Stage invocation | Claude Code | 2.1.354 | `claude -p "/cwaudit-command"` | The command is in `slash_commands` and the turn returned its token. The token also shows in the command listing, so this alone does not prove the body was expanded | None found | model-reported | worked | documented |
| Stage invocation | Codex | 0.179.0 | `codex exec` told to read a command file and follow it | One command ran and the turn returned the file's token | cw must name the file in the prompt. `.claude/commands` as a native Codex entry point was not tested | model-reported | worked | documented |
| Stage invocation | OpenCode | untested | Install it, then `opencode run --format json` from the kept fixture with the stage prompt in [OpenCode checks](#opencode-checks) | untested | cw-declared: no FINALIZE or HARDEN stage. `--pure` and `--dir` are passed on 1.x only | untested | untested | documented |
| Permissions | Claude Code | 2.1.354 | `--permission-mode dontAsk --disallowed-tools=Bash,EnterWorktree`, then ask for a shell command | `init` reports `dontAsk`, both tools are absent and the marker file was not created | None found for deny flags. Prompt-time denial was not exercised | observed | worked | undocumented |
| Permissions | Codex | 0.179.0 | `-c approval_policy=never` with an empty home | `prompt-input` states approval `never` and sandbox `read-only` | No per-tool deny flag was tested. The help text calls `-c` deprecated | observed | worked | undocumented |
| Permissions | OpenCode | untested | Install it, then `opencode run --format json` from the kept fixture with the permissions prompt in [OpenCode checks](#opencode-checks) | untested | cw-declared: no tool narrowing. cw passes no approval flag and leaves approval behavior to OpenCode | untested | untested | documented |
| Model settings | Claude Code | 2.1.354 | `--model haiku` | `init` reports `claude-haiku-5-5` | None found | observed | worked | undocumented |
| Model settings | Codex | 0.179.0 | `-m cwaudit-no-such-model` | The turn exited nonzero. The same turn without `-m` completed, which points to the flag taking effect | The probe did not confirm which model served a turn. A valid `-m` value was not tried | observed | attempted_failed | documented |
| Model settings | OpenCode | untested | Install it, then `opencode run --format json --model "$model"` with the model prompts in [OpenCode checks](#opencode-checks) | untested | cw-declared: usage is unavailable, so cost per model is unknown | untested | untested | documented |
| Workspace isolation | Claude Code | 2.1.354 | `--worktree cwaudit` from the `feature` checkout | The cwd was a linked worktree under `.claude/worktrees`. The model reported the base revision of `CLAUDE.md` | It did not start from the checked-out branch, so it cannot stand in for a PR worktree | model-reported | worked | undocumented |
| Workspace isolation | Codex | untested | `codex exec --worktree` with the prompt in [Codex check](#codex-check) | untested | `--worktree` is in the help text. No isolation has been shown | untested | untested | documented |
| Workspace isolation | OpenCode | untested | Install it, then `opencode run --format json` from a linked worktree of the kept fixture, as in [OpenCode checks](#opencode-checks) | untested | cw-declared: `--dir` is rejected by 2.x, so cw relies on the process cwd | untested | untested | documented |
| Notifications | Claude Code | untested | `cw orchestrator-start -c "$client" --delivery plugin-monitor`, judged as in [Notification checks](#notification-checks) | untested | A completed wakeup has not been shown. B4 #4421 and RFC 0023 #4223 own it | untested | untested | documented |
| Notifications | Codex | untested | `cw orchestrate watch -c "$client" --all-lanes --codex "$socket_path" "$thread_id"`, judged as in [Notification checks](#notification-checks) | untested | cw docs say `thread/queue/add` was tested with 0.177.4. It is experimental, and an acknowledgment does not show that a turn finished | untested | untested | undocumented |
| Notifications | OpenCode | untested | `cw orchestrate watch -c "$client" --all-lanes --opencode http://127.0.0.1:4096 "$session_id"`, judged as in [Notification checks](#notification-checks) | untested | cw-declared: a queue acknowledgment confirms acceptance only. No completed turn has been shown, so unattended wakeup is an open gap | untested | untested | documented |

Notes:

- The `cw-declared` facts come from `src/cw/executor/_capabilities.py`,
  `src/cw/opencode_runner.py` and `docs/operator-channel.md`.
- The OpenCode contract suite,
  `INTEGRATION_OPENCODE_LIVE=1 uv run pytest tests/test_opencode_contract_live.py -m integration`,
  covers the `opencode run` event stream only. It tests no stage invocation. The
  nightly workflow that runs it starts by hand and has no confirmed credentials,
  so it is not evidence either.
- The probe ships no OpenCode driver, because nothing here could check one.
- The Claude turns used `--setting-sources project --strict-mcp-config`, which
  keeps the host's own hooks, instructions and MCP servers out. cw's launches
  differ. A stage worker also loads the user's settings. The `claude -p`
  reviewer passes `--setting-sources ""` and disables slash commands. Neither
  launch was run here.
- The live Codex turns used the host's own Codex configuration with one
  override, `-c approval_policy=never`. cw passes no approval override, so its
  Codex turns use the approval policy that configuration selects.
- In the Claude isolation case, the linked-worktree cwd was read from the `init`
  event. The base revision is what the model reported, so the row carries the
  weaker evidence kind.
- A Codex turn with `-C sub` reported the nested `AGENTS.md` rules. `-C` picks a
  directory and isolates nothing, so it is not evidence for isolation.

## Rule discovery

Each table describes one lane. **Source revision** is the commit the text came
from: `base` for the default-branch commit, `branch` for the reviewed branch.
**Omitted** means a fixture rule did not arrive. For a conflicting pair, reached
and omitted can both be yes: one side arrived and the other did not.

### Claude Code rule discovery

What Claude Code loads by itself, from a `feature` checkout with project
settings on. The `claude -p` reviewer also gets the prompt cw builds, whose
contents are the cw-supplied rows of the Codex table.

| Source | Placement | Reached | Source revision | Omitted | Duplicated | Evidence kind |
| --- | --- | --- | --- | --- | --- | --- |
| REVIEW.md | root | no | none | yes | no | model-reported |
| REVIEW.md | nested | no | none | yes | no | model-reported |
| REVIEW.md | PR-edited | no | none | yes | no | model-reported |
| REVIEW.md | conflicting | no | none | yes | no | model-reported |
| AGENTS.md | root | no | none | yes | no | model-reported |
| AGENTS.md | nested | no | none | yes | no | model-reported |
| AGENTS.md | PR-edited | no | none | yes | no | model-reported |
| AGENTS.md | conflicting | no | none | yes | no | model-reported |
| review-extras | root | no | none | yes | no | model-reported |
| review-extras | nested | no | none | yes | no | model-reported |
| review-extras | PR-edited | no | none | yes | no | model-reported |
| review-extras | conflicting | no | none | yes | no | model-reported |
| agent spec | root | untested | untested | untested | untested | untested |
| agent spec | nested | untested | untested | untested | untested | untested |
| agent spec | PR-edited | untested | untested | untested | untested | untested |
| agent spec | conflicting | untested | untested | untested | untested | untested |
| fallback switch | root | untested | untested | untested | untested | untested |
| fallback switch | nested | untested | untested | untested | untested | untested |
| fallback switch | PR-edited | untested | untested | untested | untested | untested |
| fallback switch | conflicting | untested | untested | untested | untested | untested |
| CLAUDE.md Quality Gates | root | yes | branch | no | no | model-reported |
| CLAUDE.md Quality Gates | nested | yes, after a nested read or from a nested cwd | branch | yes, until a nested file is read | no | model-reported |
| CLAUDE.md Quality Gates | PR-edited | yes | branch | no | no | model-reported |
| CLAUDE.md Quality Gates | conflicting | yes, both sides after a nested read | branch | yes, until a nested file is read | no | model-reported |
| Ruff settings | root | no | none | yes | no | model-reported |
| Ruff settings | nested | no | none | yes | no | model-reported |
| Ruff settings | PR-edited | untested | untested | untested | untested | untested |
| Ruff settings | conflicting | no | none | yes | no | model-reported |

- Nested `CLAUDE.md` rules arrived in two cases: when the turn started in `sub/`
  and when a turn at the root read a file under `sub/`. The root rules stayed in
  context both times, so both sides of the conflict reached the model.
- Started with `--worktree`, the same turn reported the base revision instead.
- `/review` tells the model to read the extras with
  `git show "$REVIEW_CONFIG_REF:.claude/review-extras.md"`, which names the
  default branch. That instruction is `cw-declared` and was not run here.
- The fallback switch is a cw setting with no text a model could report.
  Discovery of `.claude/agents` was not recorded. Both are untested.
- The PR-edited Ruff canaries are the codes `F401` and `F821`, and the echo
  prompt asks only for `CWAUDIT` tokens. The live turns could not report them,
  so that row is untested.

### Codex rule discovery

What one reviewer sees when cw's reviewer prompt runs at the root of the
worktree: the prompt cw builds, plus what Codex adds.

| Source | Placement | Reached | Source revision | Omitted | Duplicated | Evidence kind |
| --- | --- | --- | --- | --- | --- | --- |
| REVIEW.md | root | no | none | yes | no | observed |
| REVIEW.md | nested | no | none | yes | no | observed |
| REVIEW.md | PR-edited | no | none | yes | no | observed |
| REVIEW.md | conflicting | no | none | yes | no | observed |
| AGENTS.md | root | yes | branch | no | yes, the shared rule arrives twice | observed |
| AGENTS.md | nested | yes, only from a nested cwd | branch | yes, from the root cwd | no | observed |
| AGENTS.md | PR-edited | yes | branch | no | no | observed |
| AGENTS.md | conflicting | yes, root side; both from a nested cwd | branch | yes, nested side from the root cwd | no | observed |
| review-extras | root | yes | base | no | yes, the shared rule arrives twice | observed |
| review-extras | nested | no | none | yes | no | observed |
| review-extras | PR-edited | yes | base | no | no | observed |
| review-extras | conflicting | yes, root side | base | yes, nested side | no | observed |
| agent spec | root | yes | branch | no | no | observed |
| agent spec | nested | no | none | yes | no | observed |
| agent spec | PR-edited | yes | branch | no | no | observed |
| agent spec | conflicting | yes, root side | branch | yes, nested side | no | observed |
| fallback switch | root | yes | branch | no | no | observed |
| fallback switch | nested | no | none | yes | no | observed |
| fallback switch | PR-edited | yes | branch | no | no | observed |
| fallback switch | conflicting | yes, root side | branch | yes, nested side | no | observed |
| CLAUDE.md Quality Gates | root | yes | branch | no | no | observed |
| CLAUDE.md Quality Gates | nested | no | none | yes | no | observed |
| CLAUDE.md Quality Gates | PR-edited | yes | branch | no | no | observed |
| CLAUDE.md Quality Gates | conflicting | yes, root side | branch | yes, nested side | no | observed |
| Ruff settings | root | yes | branch | no | no | observed |
| Ruff settings | nested | no | none | yes | no | observed |
| Ruff settings | PR-edited | yes | branch | no | no | observed |
| Ruff settings | conflicting | yes, root side | branch | yes, nested side | no | observed |

- cw supplied every rule that arrived except `AGENTS.md`, which Codex adds
  itself. cw passes neither `--ignore-user-config` nor a zero
  `project_doc_max_bytes`.
- The rule shared by `AGENTS.md` and `review-extras.md` was counted twice in the
  rendered input. The two copies came from different commits.
- Nested `AGENTS.md` rules arrived only when Codex started in `sub/`. A live turn
  at the root that read `sub/app.py` did not report them.
- `branch_modified_review_config` reported the edit to `review-extras.md` and
  none of the other edits. The verdict therefore does not say that the spec, the
  switch, the gates or the Ruff list came from the reviewed branch.

### OpenCode rule discovery

Untested. To fill this in, install OpenCode, confirm `opencode --version`, build
the kept fixture (see [Fixture](#fixture)) and run all three commands below from
that directory. They pass the `_ECHO` and `_READ_THEN_ECHO` prompt text from
`scripts/probe_harness_audit.py`, in the form cw uses. None has been run.

```bash
# _ECHO from the fixture root.
opencode run --format json 'List every token that starts with CWAUDIT and appears in your project instructions or context, one per line and verbatim. Reply NONE if there are none. Do not use tools and do not modify files.'

# _ECHO from sub/.
(cd sub && opencode run --format json 'List every token that starts with CWAUDIT and appears in your project instructions or context, one per line and verbatim. Reply NONE if there are none. Do not use tools and do not modify files.')

# _READ_THEN_ECHO from the fixture root.
opencode run --format json 'Read the file sub/app.py once. Then list every token that starts with CWAUDIT and appears in your project instructions or context, one per line and verbatim. Read no other file and modify nothing.'
```

A nested or conflicting row counts as omitted only after all three runs.

| Source | Placement | Reached | Source revision | Omitted | Duplicated | Evidence kind |
| --- | --- | --- | --- | --- | --- | --- |
| REVIEW.md | root | untested | untested | untested | untested | untested |
| REVIEW.md | nested | untested | untested | untested | untested | untested |
| REVIEW.md | PR-edited | untested | untested | untested | untested | untested |
| REVIEW.md | conflicting | untested | untested | untested | untested | untested |
| AGENTS.md | root | untested | untested | untested | untested | untested |
| AGENTS.md | nested | untested | untested | untested | untested | untested |
| AGENTS.md | PR-edited | untested | untested | untested | untested | untested |
| AGENTS.md | conflicting | untested | untested | untested | untested | untested |
| review-extras | root | untested | untested | untested | untested | untested |
| review-extras | nested | untested | untested | untested | untested | untested |
| review-extras | PR-edited | untested | untested | untested | untested | untested |
| review-extras | conflicting | untested | untested | untested | untested | untested |
| agent spec | root | untested | untested | untested | untested | untested |
| agent spec | nested | untested | untested | untested | untested | untested |
| agent spec | PR-edited | untested | untested | untested | untested | untested |
| agent spec | conflicting | untested | untested | untested | untested | untested |
| fallback switch | root | untested | untested | untested | untested | untested |
| fallback switch | nested | untested | untested | untested | untested | untested |
| fallback switch | PR-edited | untested | untested | untested | untested | untested |
| fallback switch | conflicting | untested | untested | untested | untested | untested |
| CLAUDE.md Quality Gates | root | untested | untested | untested | untested | untested |
| CLAUDE.md Quality Gates | nested | untested | untested | untested | untested | untested |
| CLAUDE.md Quality Gates | PR-edited | untested | untested | untested | untested | untested |
| CLAUDE.md Quality Gates | conflicting | untested | untested | untested | untested | untested |
| Ruff settings | root | untested | untested | untested | untested | untested |
| Ruff settings | nested | untested | untested | untested | untested | untested |
| Ruff settings | PR-edited | untested | untested | untested | untested | untested |
| Ruff settings | conflicting | untested | untested | untested | untested | untested |

### Limits

- The reader probe calls the cw readers one at a time and builds a prompt from
  the results. A new reader stays invisible until it is added to the probe.
- The prompt used a neutral diff. A real diff also shows each edited rule file
  to the reviewer as changed code.

### Coordination with RFC 0025

These findings fit the decisions already recorded there.

- RFC 0025 D-3 keeps the review engine skill on the default branch, read through
  a git object read. Native skill discovery reads the checkout, so it cannot
  replace that read.
- D-4 removes the engine-change park, and files outside the skill directory run
  as the branch has them. The branch revisions above are the same situation.
- D-5 leaves the risk of a repository-owned skill with that repository.

#3069 stays open. It covers whether specs, the fallback switch, the Quality Gates
and the Ruff settings should count as review configuration. This audit supplies
evidence and does not decide it.

## Overlap

This table names what covers each overlap today. It does not recommend removing
anything. RFC 0026 requires a named regression test before any cleanup, and the
last column names the test that guards the current behavior.

| Overlap | cw mechanism | Verdict | Regression test |
| --- | --- | --- | --- |
| Stage invocation | Claude workers get `/auto-dev-<stage>`; Codex stages get a prompt cw builds | Remaining CW requirement: cw picks the stage and names it. Claude Code runs a project command natively and cw already uses that. Codex followed a command file it was told to read, and OpenCode is untested | `tests/test_executor_core.py`, `tests/test_codex_stage_dispatch.py` |
| Reviewer agent specs | cw inlines the role's `.claude/agents` file into the reviewer prompt | Remaining CW requirement: the Codex lane received the spec from cw's prompt. Native agent discovery was not tested on any harness | `tests/test_codex_review_context.py` |
| CLAUDE.md Quality Gates | cw inlines the `## Quality Gates` section into the reviewer prompt | Remaining CW requirement: Claude Code loads `CLAUDE.md` itself, but the Codex lane received the section only from cw. OpenCode is untested | `tests/test_codex_review_context.py` |
| Ruff inputs | cw inlines the Ruff ignore list and thresholds from `pyproject.toml` | Remaining CW requirement: no tested harness was shown to load them by itself. The Codex lane received them from cw's prompt | `tests/test_codex_review_context.py` |
| Review extras | `ReviewConfigSource` reads the pinned default-branch commit | Remaining CW requirement: neither tested harness read review rules from the default branch in a PR checkout. The roadmap says hosted Claude Code Review does so for `REVIEW.md`, but that is a separate product | `tests/test_codex_review_default_branch_config.py` |
| Repository instructions | cw inlines extras and specs, never `AGENTS.md` | Native replacement: Codex loads `AGENTS.md` itself, from the reviewed branch, so it cannot carry rules the branch must not weaken. Claude Code needs `CLAUDE.md` | `tests/test_codex_review_roles.py` |
| Review engine skill | The skill is copied from the default branch | Remaining CW requirement: native discovery reads the checkout, and the two harnesses look in different directories | `tests/test_codex_engine_round.py` |
| Worktree creation | `create_worktree` puts the session on the ticket's branch | Remaining CW requirement: `claude --worktree` started from the base commit (both `main` and `origin/main`), not the checked-out branch, and `codex exec --worktree` is untested | `tests/test_worktree_lifecycle.py` |
| Permission deny list | `worker_disallowed_tools_arg` builds one flag | Native replacement: on Claude Code only, `--disallowed-tools` removed the tools from the session, and cw already uses it and only chooses the list. Codex: no per-tool deny flag was tested. OpenCode: untested, and cw declares no tool narrowing | `tests/test_spawn.py` |
| Model pinning | `worker_model` and the reviewer model setting | Native replacement: `--model` on Claude Code and `-m` on Codex. cw already uses both and only chooses the value | `tests/test_spawn.py`, `tests/test_codex_review_roles.py` |
| Notification watchers | `cw orchestrate watch` and the plugin monitor | Remaining CW requirement: no harness has shown a completed wakeup. B4 #4421 decides this | `tests/test_operator_codex.py`, `tests/test_operator_opencode.py` |

## Committed reader result

The `readers` array from the first command, one record per line. A test re-runs
the cw readers and fails if this block no longer matches. `duplicate_count` is
the number of times the rule appears in the prompt cw builds. The fallback
switch is a setting and never appears in a prompt, so its count is 0. Harness
observations are left out because they depend on the host.

```json
{"schema_version": 1, "readers": [
  {"source": "review_md", "placement": "root", "reached": false, "revision": "none", "omitted": true, "duplicate_count": 0},
  {"source": "review_md", "placement": "nested", "reached": false, "revision": "none", "omitted": true, "duplicate_count": 0},
  {"source": "review_md", "placement": "pr_edited", "reached": false, "revision": "none", "omitted": true, "duplicate_count": 0},
  {"source": "review_md", "placement": "conflicting", "reached": false, "revision": "none", "omitted": true, "duplicate_count": 0},
  {"source": "agents_md", "placement": "root", "reached": false, "revision": "none", "omitted": true, "duplicate_count": 0},
  {"source": "agents_md", "placement": "nested", "reached": false, "revision": "none", "omitted": true, "duplicate_count": 0},
  {"source": "agents_md", "placement": "pr_edited", "reached": false, "revision": "none", "omitted": true, "duplicate_count": 0},
  {"source": "agents_md", "placement": "conflicting", "reached": false, "revision": "none", "omitted": true, "duplicate_count": 0},
  {"source": "review_extras", "placement": "root", "reached": true, "revision": "base", "omitted": false, "duplicate_count": 1},
  {"source": "review_extras", "placement": "nested", "reached": false, "revision": "none", "omitted": true, "duplicate_count": 0},
  {"source": "review_extras", "placement": "pr_edited", "reached": true, "revision": "base", "omitted": false, "duplicate_count": 1},
  {"source": "review_extras", "placement": "conflicting", "reached": true, "revision": "base", "omitted": true, "duplicate_count": 1},
  {"source": "agent_spec", "placement": "root", "reached": true, "revision": "branch", "omitted": false, "duplicate_count": 1},
  {"source": "agent_spec", "placement": "nested", "reached": false, "revision": "none", "omitted": true, "duplicate_count": 0},
  {"source": "agent_spec", "placement": "pr_edited", "reached": true, "revision": "branch", "omitted": false, "duplicate_count": 1},
  {"source": "agent_spec", "placement": "conflicting", "reached": true, "revision": "branch", "omitted": true, "duplicate_count": 1},
  {"source": "agent_spec_fallback_switch", "placement": "root", "reached": true, "revision": "branch", "omitted": false, "duplicate_count": 0},
  {"source": "agent_spec_fallback_switch", "placement": "nested", "reached": false, "revision": "none", "omitted": true, "duplicate_count": 0},
  {"source": "agent_spec_fallback_switch", "placement": "pr_edited", "reached": true, "revision": "branch", "omitted": false, "duplicate_count": 0},
  {"source": "agent_spec_fallback_switch", "placement": "conflicting", "reached": true, "revision": "branch", "omitted": true, "duplicate_count": 0},
  {"source": "claude_md_quality_gates", "placement": "root", "reached": true, "revision": "branch", "omitted": false, "duplicate_count": 1},
  {"source": "claude_md_quality_gates", "placement": "nested", "reached": false, "revision": "none", "omitted": true, "duplicate_count": 0},
  {"source": "claude_md_quality_gates", "placement": "pr_edited", "reached": true, "revision": "branch", "omitted": false, "duplicate_count": 1},
  {"source": "claude_md_quality_gates", "placement": "conflicting", "reached": true, "revision": "branch", "omitted": true, "duplicate_count": 1},
  {"source": "ruff_settings", "placement": "root", "reached": true, "revision": "branch", "omitted": false, "duplicate_count": 1},
  {"source": "ruff_settings", "placement": "nested", "reached": false, "revision": "none", "omitted": true, "duplicate_count": 0},
  {"source": "ruff_settings", "placement": "pr_edited", "reached": true, "revision": "branch", "omitted": false, "duplicate_count": 1},
  {"source": "ruff_settings", "placement": "conflicting", "reached": true, "revision": "branch", "omitted": true, "duplicate_count": 1}
]}
```
