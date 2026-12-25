---
description: Set up a repository for cw, with a preview, a human-merge default and an undo
argument-hint: [--reset]
allowed-tools: Bash, Read, Write, Glob, Grep, Agent, AskUserQuestion
---

# /setup — Project Setup Checklist

Set up one repository for `cw`: preview every change, ask who merges, register the client, write `.claude/project-config.yaml`, and check that the first PR waits for a human unless the owner chose otherwise. Downstream commands like `/graduate-plan` read the config for tracking and plan-exit preferences. Quality gate detection is handled separately by `prep_pr_state.py`.

`.claude/` remains the canonical project-local namespace even when this workflow is reused from Codex or another wrapper. Do not introduce a parallel `.codex/` config tree for the same project concepts.

## Arguments

- **--reset**: Regenerate config from scratch (ignore existing config). It never overwrites an explicit `pr.auto_merge` value.

## Checklist

Work through the steps in order. The discovery checks, interview questions, config template and ship-it bootstrap are in the reference sections below; the steps say when to use them.

### Step 1: Ask what to set up

Ask for the repository, the harness (Claude Code, Codex or OpenCode) and what you may change: files in the repository, this machine's `cw` configuration, or only a preview.

Look for `.claude/project-config.yaml` at the main checkout root. If it exists and `--reset` was not passed, read it and ask: "Found existing project config. Want to update it, or start fresh?" Then run **Discovery** and **Interview** below.

### Step 2: Preview every change

Show this before any write, and get a yes for each table:

1. **Repository.** One row for each file you would create or edit, with what changes: `.claude/project-config.yaml` with its exact `pr:` lines, and the ship-it file if one is missing.
2. **Machine.** The entry `cw init` adds to `clients.yaml`.
3. **Global grant, as a separate question.** `Bash(cw:*)` in the user settings file allows `cw` commands in every project. It is off unless the owner opts in.

### Step 3: Ask who merges

Always ask this, before `cw init`, and show the current value at the main checkout root:

> "Who merges the PRs? `pr.auto_merge: false` leaves every PR open for a human (the default). `true` lets cw arm auto-merge, so a PR merges with nobody watching once its checks pass."

- The answer is written only when there is no config file.
- A config file without the key stays as it is. Report `unset: current behavior allows arming`, and say how to choose: add `pr.auto_merge: false` or `true`.
- Never overwrite an explicit value, including under `--reset`.
- **Headless:** there is nobody to ask. Write `false`, only when there is no config file and no explicit key, and say so in the preview.

### Step 4: Register the client

Run `cw config show` to list the clients. If one already names this repository, skip `cw init` and use that name.

Otherwise find the repository's default branch first, because `cw init` records `main` unless told otherwise. `git symbolic-ref refs/remotes/origin/HEAD` names it when set. For a repository with no `origin` remote, use the branch checked out in the main checkout (`git -C <main checkout> symbolic-ref --short HEAD`) and show it in the preview. When there is an `origin` remote and its default branch is unknown, or no branch can be read, ask the owner to confirm the branch; do not guess `main` or `master`. Headless with no determinable branch: do not register. Stop, and report that the default branch is unknown.

Then run `cw init <name> --path . --branch <default> --no-onboarding`, adding `--auto-merge` or `--no-auto-merge` to carry the answer from Step 3 (headless: neither flag). It starts no service and adds no global grant. It writes the merge setting first and then registers the client.

- **`cw init` refuses registration:** stop. Setup is not complete: do not enqueue or dispatch anything. Show the cause and fix it named, then resume from this step after the fix. For a repository with no main checkout (bare, submodule or separate git dir) the fix is to commit these lines to the default branch first, with `false` unless the owner chose otherwise:

  ```yaml
  pr:
    auto_merge: false
  ```

- **`cw init --auto-merge` exits nonzero after registering:** it could not verify the merge handoff, so the setting stays `false`. Report the missing evidence it named and finish the approved setup, but do not enqueue or dispatch.
- **The owner declined this machine's `cw` configuration:** skip `cw init`. No client is registered, so Steps 5, 6 and 10 run without the setup record.
- **`cw init` was skipped and there is no config file:** Step 5 writes the answer itself, at the main checkout root. With no main checkout, tell the owner to commit the setting to the default branch first. For `true`, run the two required checks of Step 8 first, and write `false` if either cannot be read.

The guided single-issue path (`/guided-issue <ticket-id>`) stays available whatever happens here. It uses no dispatcher. It does need a registered client, and it asks before it adds one. The guided flow has been run live on v1.135.0 up to PR creation, in one session. The merge and a resumed run have not been shown.

### Step 5: Write the files, recording each edit

For each file you are about to create or edit:

```bash
cw init <name> --record-before <file>
```

Make the edit, then immediately run:

```bash
cw init <name> --record-after <file>
```

The record is what lets Step 10 undo the edit. Do not record `clients.yaml`; `cw init` does that itself.

**With no client registered:** both commands need a registered client, so make the edits without `--record-before` and `--record-after`. Step 10's undo does not cover them. Tell the owner that the file list from the Step 2 preview is what to revert by hand.

- Write `.claude/project-config.yaml` from the **Config template**. Keep an existing `pr.auto_merge` line exactly as it is, including the one `cw init` just wrote. Do not add the key to a config that had none.
- Bootstrap ship-it if the repository has none (see **Bootstrap Per-Project `/ship-it`**).
- Write nothing when nothing changed. A second run must leave no diff.

### Step 6: Global grant, only if the owner opted in

Do not edit permission settings yourself. The user settings file can hold secrets, so never Read, `cat` or otherwise print it. Do not copy the file anywhere. Compare a hash of the file with the grant removed, so that only the hash reaches you:

```bash
set -o pipefail
jq -S 'del(.permissions.allow[]? | select(. == "Bash(cw:*)")) | if .permissions.allow == [] then del(.permissions.allow) else . end | if .permissions == {} then del(.permissions) else . end' <settings> | sha256sum
```

Run it, then run `--record-before` on the file, then ask the owner to add `"Bash(cw:*)"` to `permissions.allow` there, changing only that line. Then run the same command again.

If the file does not exist before the owner's edit, take the first hash from an empty JSON object, never a guess:

```bash
set -o pipefail
echo '{}' | jq -S 'del(.permissions.allow[]? | select(. == "Bash(cw:*)")) | if .permissions.allow == [] then del(.permissions.allow) else . end | if .permissions == {} then del(.permissions) else . end' | sha256sum
```

- **Both commands succeed and the hashes are equal:** only the `Bash(cw:*)` entry changed. Run `--record-after` on the file.
- **Anything else** (the hashes differ, or a command fails: no `jq`, or unreadable or invalid JSON): skip `--record-after`, whoever made the change. `cw init <name> --remove` then keeps the file and reports it, so that change is not erased. Tell the owner to remove the line by hand to undo the grant.

With no client registered, skip both record commands; the owner removes that line by hand to undo it.

Without the grant a headless worker may be denied `cw` calls. This checklist demonstrates setup, not dispatch.

### Step 7: Verify the merge handoff

1. Confirm that `~/.claude/scripts/prep_pr_finalize.py`, or the repository's own copy, contains `merge_policy`. An older script does not read the committed setting.
2. For a `false` setup, both of these must print `false`:

   ```bash
   ~/.claude/scripts/prep_pr_finalize.py check-merge-allowed --repo-path <repo> --no-pr
   ~/.claude/scripts/prep_pr_finalize.py check-automerge-allowed --repo-path <repo>
   ```

   Before a PR exists they read the local copies only. They may print an information line naming `git remote set-head origin -a`. That is not a failure.
3. A repository with no main checkout cannot be checked this way. Confirm the committed line with `git show origin/<default>:.claude/project-config.yaml`.
4. Confirm that the ship-it file arms auto-merge only through `arm-automerge` and runs no direct `gh pr merge`.

**If any check in this step fails:** report which one and the fix (for example, update the installed scripts). Do not enqueue or dispatch until the check passes.

### Step 8: Verify who can merge

This step applies to repositories with a GitHub PR flow; step 9 covers the rest.

These checks only read. Report them separately from the merge setting.

**Required.** Both facts must be readable:

- Who can merge:

  ```bash
  gh repo view --json nameWithOwner,viewerPermission
  gh api --paginate "repos/<owner>/<repo>/collaborators?per_page=100" --jq '.[] | select(.permissions.push) | .login'
  ```

- Whether auto-merge is off for the PR: `gh pr view <n> --json autoMergeRequest`. Before a PR exists, `gh pr list --json number,autoMergeRequest` must be readable.

If either cannot be read, name the missing evidence and finish the approved repository and machine configuration. Do not enqueue, dispatch or write `auto_merge: true`. An acknowledgment from the owner does not replace the evidence. The guided single-issue path stays available.

**Information only.** Report `allow_auto_merge`, branch protection and rulesets, and name what you could not read. Missing protection or rulesets evidence does not block.

Say this plainly: `pr.auto_merge: false` tells cw not to merge. It does not stop someone who holds merge credentials.

### Step 9: Repositories without PRs

This applies when `pr.tool` is `local`, there is no `origin` remote, or `origin` is not on GitHub.

- **With an `origin` remote:** enqueue with `--hold-finalize` so the work stops at a reviewed branch. Then show the human the branch name, `git diff <base>...<branch>`, and the merge command to run: `git merge <branch>` from `<base>`.
- **No `origin` remote:** cw cannot dispatch to this repository, because the pipeline fetches from `origin` and pushes to it. Say so, and do not enqueue. Setup ends with the repository registered, and the owner merges any local branch themselves.

### Step 10: Confirm, and show the undo

Show the config that was written, and say:

- "Config written to `.claude/project-config.yaml`. Commit it: the copy on the default branch is what a feature branch cannot loosen."
- "`/graduate-plan` reads this config for tracking and plan-exit preferences. Quality gates are auto-detected by `prep_pr_state.py`."
- "Edit the file anytime, or re-run `/setup`."

If the setup files go in as a PR, move the untracked local copies aside before pulling the merged PR.

To undo the setup, preview it and then run it:

```bash
cw init <name> --remove --dry-run
cw init <name> --remove
```

It restores or deletes only files nobody has edited since setup, and names each one it keeps. With no client registered there is no setup record and these commands do not apply: revert the files in the Step 2 preview by hand.

### Notes

- **Start small.** Take one issue through with no dispatcher running. Next, run ticks by hand or from a session loop. Add services last. Run one dispatcher at a time.
- **Harness support.** `docs/rfc-0026-s1-harness-audit-2026-12.md` in the cw repository records what was tested on each harness. The OpenCode notification wakeup is untested, and this checklist has not been demonstrated on Codex or OpenCode.

## Discovery

Run these checks silently and collect results (no user input needed):

**Language/framework detection** — check which files exist:
- `pyproject.toml`, `setup.py`, `setup.cfg` → Python
- `package.json` → JavaScript/TypeScript
- `Cargo.toml` → Rust
- `go.mod` → Go
- `Gemfile` → Ruby
- `pom.xml`, `build.gradle` → Java
- `mix.exs` → Elixir

**MCP servers** — check for MCP configuration:
```bash
cat .mcp.json 2>/dev/null
cat .vscode/mcp.json 2>/dev/null
```
Parse the JSON to list available MCP server names.

**CLI tools** — check which are installed:
```bash
command -v gh && echo "gh:found"
command -v glab && echo "glab:found"
command -v linear && echo "linear:found"
command -v jira && echo "jira:found"
command -v cw && echo "cw:found"
```

**Quality gate tools** — check what's available, considering the detected language:

For Python:
```bash
command -v ruff || uv run ruff --version 2>/dev/null
command -v mypy || uv run mypy --version 2>/dev/null
command -v pytest || uv run pytest --version 2>/dev/null
command -v black || uv run black --version 2>/dev/null
```

For JavaScript/TypeScript:
```bash
npx eslint --version 2>/dev/null
npx tsc --version 2>/dev/null
npx jest --version 2>/dev/null || npx vitest --version 2>/dev/null
npx prettier --version 2>/dev/null
```

For Rust:
```bash
cargo clippy --version 2>/dev/null
cargo test --version 2>/dev/null
```

For Go:
```bash
go vet --help 2>/dev/null
go test --help 2>/dev/null
command -v golangci-lint
```

Also check `pyproject.toml`, `package.json`, etc. for configured tool sections (e.g., `[tool.ruff]`, `"eslintConfig"`, scripts like `"lint"`, `"test"`, `"typecheck"`).

## Interview

Present discovery results and ask focused questions to fill gaps. Only ask what you can't determine automatically.

**Tracking system:**
- If MCP servers include notion/linear: "I found [Notion/Linear] MCP server. Want to use it for tracking work items?"
- If `gh` is installed: "I detected `gh` CLI. Want to use GitHub Issues for tracking?"
- If nothing found: "I didn't find a tracking system. Options: `github-issues` (install `gh`), `notion` (add Notion MCP), `linear` (add Linear MCP), or `local` (track in plan files only). Which do you prefer?"

**Quality gates:**
- Present what you found: "I detected these quality tools: [ruff, mypy, pytest]. I'd configure these gates:"
  - Show the proposed commands
- "Want to use these, or adjust?"
- If nothing found: "What commands verify your code is correct? (lint, typecheck, test)"
- If the project's CLAUDE.md names a required post-checkout step (e.g. Godot's `--import` pass), offer `tests.prepare` (#2179): "This project needs `<command>` after checkout before tests run. Add it as `tests.prepare`?"

**PR creation:**
- If `gh` found: "Use `gh pr create` for PRs?" (default yes)
- If `glab` found: "Use `glab mr create` for merge requests?"
- If neither: "How do you create PRs? I can prepare the description for manual creation."

**PR conventions** (drives a project-local `/ship-it` — see `templates/ship-it-template.md`):
- Base branch: default to `main` unless `git symbolic-ref refs/remotes/origin/HEAD` points elsewhere. Confirm with user.
- Template: check for `.github/pull_request_template.md` or `docs/pr-template.md`. If found, ask "Use `<path>` as the PR body template?"; else leave blank (ship-it will generate a minimal body).
- Required labels: "Any labels every PR should carry (e.g., `automated`, `auto-dev`, team tags)? Comma-separated, or skip."
- Required reviewers: "Any GitHub usernames or team slugs that should be auto-requested? Comma-separated, or skip."
- Auto-merge: asked in Step 3. Do not ask it again.
- Draft by default: "Create PRs as draft? (yes/no, default no)"

**Plan exit behavior:**
- "When a plan is approved, how should I proceed?"
  - `suggest` (default): "I'll assess scope and suggest a track — you confirm"
  - `auto`: "I'll assess and dispatch automatically"
  - `ask`: "I'll always ask which track to take"

## Quality gate commands

Based on discovery and user input, construct the exact commands. Use the project's runner where possible:

| Detected Setup | Lint Command | Type Command | Test Command |
|----------------|-------------|-------------|-------------|
| `pyproject.toml` + ruff + uv | `uv run ruff check .` | `uv run mypy .` | `uv run pytest -x` |
| `pyproject.toml` + ruff (no uv) | `ruff check .` | `mypy .` | `pytest -x` |
| `package.json` + eslint | `npm run lint` (if script exists) or `npx eslint .` | `npm run typecheck` (if script exists) or `npx tsc --noEmit` (root tsconfig) | `npm test` |
| `Cargo.toml` | `cargo clippy -- -D warnings` | (included in clippy) | `cargo test` |
| `go.mod` | `golangci-lint run` or `go vet ./...` | (included in vet) | `go test ./...` |

Check for `scripts` in `package.json` or `[tool.pytest]` etc. to use project-specific commands.

## Config template

Write `.claude/project-config.yaml` at the main checkout root. Create the `.claude/` directory if it doesn't exist. Step 5 says how to record the edit and what to keep.

```yaml
# Written by /setup — edit freely, re-run /setup to regenerate

tracking:
  primary:
    system: <github-issues|notion|linear|local>
    mcp_server: <server name if applicable, else null>
    # true makes cw file review-debt tickets at deferral time (github-issues
    # only); set false for a repo that must not auto-publish deferred findings.
    auto_create_issues: true
    auto_close_on_complete: true

review:
  self_review: true
  max_cycles: 3

pr:
  tool: <gh|glab|local>
  auto_create: false
  branch_pattern: "{type}/{plan_id}"
  base: main                          # default base branch for PRs
  template_path: <path or null>       # e.g., .github/pull_request_template.md — null = generate minimal body
  labels: []                          # labels applied to every PR (e.g., ["automated", "auto-dev"])
  reviewers: []                       # GitHub usernames/team slugs auto-requested (e.g., ["my-team", "alice"])
  auto_merge: false                   # false: a human merges. Keep an existing line as it is; true only per Step 3
  draft_default: false                # create PRs as draft
  title_format: "{ticket-id}: {summary}"  # tokens: {ticket-id}, {summary}, {type}, {branch}

# Optional (#2179): a post-checkout step the impl gate runs before the test command.
# tests:
#   prepare: <shell command>          # e.g. godot --headless --path game --import

plan_exit:
  mode: <suggest|ask|auto>
```

## Bootstrap Per-Project `/ship-it`

`/prep-pr` and `/auto-dev` both require a per-project ship-it — there is no global fallback (by design: accidental loading was bad). It may be a command (`.claude/commands/ship-it.md`) or a skill (`.claude/skills/ship-it/SKILL.md`, `.agents/skills/ship-it/SKILL.md`); `/prep-pr` Step 8 probes all three. `/setup` offers to copy the command template into the current repo so these pipelines work out of the box.

1. **Check existence — probe every layout `/prep-pr` probes, not just the
   command path.** A repo whose ship-it is a skill already has a working
   ship-it; bootstrapping a command stub next to it would shadow the real one
   (Step 8 prefers the command when both exist), which is worse than the
   missing-ship-it case this step exists to fix.
   ```bash
   for candidate in .claude/commands/ship-it.md \
                    .claude/skills/ship-it/SKILL.md \
                    .agents/skills/ship-it/SKILL.md; do
     [ -f "$candidate" ] && echo "exists $candidate"
   done
   ```

2. **If no layout matched**, ask the user:
   > "This repo has no ship-it — probed `.claude/commands/ship-it.md`, `.claude/skills/ship-it/SKILL.md`, and `.agents/skills/ship-it/SKILL.md`. `/prep-pr` and `/auto-dev` need one to create PRs. Copy the command template from the installed Claude home or from the checked-out `global-claude/templates/ship-it-template.md`? (yes / no / show-me)" (When run by the orchestrator or headless — e.g. because `/prep-pr` BLOCKED on "no project /ship-it" — answer **yes** and copy without asking.)

   - **yes** → copy (not symlink — symlinks = de facto global fallback, which we explicitly reject):
     ```bash
     mkdir -p .claude/commands
     TEMPLATE_SRC="${GLOBAL_CLAUDE_TEMPLATE_PATH:-$HOME/.claude/templates/ship-it-template.md}"
     [ -f "$TEMPLATE_SRC" ] || TEMPLATE_SRC="$HOME/workspace/personal/global-claude/templates/ship-it-template.md"
     /bin/cp "$TEMPLATE_SRC" .claude/commands/ship-it.md
     ```
     Then confirm: "Copied. Edit `.claude/commands/ship-it.md` to add repo-specific logic (CI bootstrap, notifications, merge queue). The 6-step skeleton must stay intact so callers get consistent output."
   - **no** → Skip. Warn: "`/prep-pr` and `/auto-dev` will fail with BLOCK until a `ship-it.md` exists in this repo."
   - **show-me** → `cat "$TEMPLATE_SRC"` and re-ask yes/no.

3. **If any layout matched**, skip silently — don't overwrite user
   customizations on a re-run, and never add a command stub beside an existing
   skill.

   **If `--reset` was passed**, name the layout that already exists and ask
   whether to overwrite *that file*. The overwrite target is the layout that
   was found, never a new one:
   - **existing command** (`.claude/commands/ship-it.md`) → on yes, run the
     `/bin/cp "$TEMPLATE_SRC" .claude/commands/ship-it.md` command from item 2's
     **yes** branch above. It overwrites that same path, which is the right
     target here.
   - **existing skill** (`…/skills/ship-it/SKILL.md`) → do NOT run that `cp`.
     It writes `.claude/commands/ship-it.md`, which would leave a command stub
     shadowing the skill (`/prep-pr` Step 8 prefers the command), which is the
     failure this step exists to prevent. There is also **no skill-flavored
     reset template** — `ship-it-template.md` carries command frontmatter
     (`description` / `argument-hint` / `allowed-tools`) and a body that tells
     the reader to copy it to `.claude/commands/ship-it.md`, so writing it into
     a `SKILL.md` produces a broken skill (no `name:`), not a reset one. Say
     that plainly and offer only: leave the skill alone (default), or hand-edit
     it. Do not synthesize a skill from the command template.
   - **skill → command migration** is a deliberate change, not a `--reset` side
     effect. Do it only when the user says that is what they want, and never as
     an inference from "yes, overwrite". When they do: copy the template to
     `.claude/commands/ship-it.md`, then remove exactly the ship-it skill —
     `rm -rf .claude/skills/ship-it` when that path is a real directory. If it
     is a symlink (`test -L .claude/skills/ship-it`), `rm` **the symlink only**
     and ask separately before touching its resolve target
     (`.agents/skills/ship-it`, typically shared with other tooling). Never
     `rm -rf` a path you have not resolved first.
