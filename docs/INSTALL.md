# Installing claude-workspace (cw)

This page covers installing cw, adding a project, upgrading, rolling back and
troubleshooting. If you want the shortest path, start with the [README](../README.md).

## Prerequisites

Install these before installing cw:

| Tool | Required | Purpose | Install |
|------|----------|---------|---------|
| [uv](https://docs.astral.sh/uv/) | Yes | Python package manager | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| [Python 3.13+](https://python.org/) | Yes | Runtime | Via uv: `uv python install 3.13` |
| [Claude Code](https://docs.anthropic.com/en/docs/claude-code) | Yes | AI coding assistant | `npm install -g @anthropic-ai/claude-code` |
| [peon-ping](https://github.com/PeonPing/peon-ping) | No | Sound notifications when Claude needs attention | `curl -fsSL peonping.com/install \| bash` |

Git 2.44 or newer is needed for merge auto-resolve (`classify_merge_conflict.py`, which
reads the index with `git merge-file --diff-algorithm`) and for its tests. CI runs git 2.56.

### Verifying Prerequisites

```bash
# Check each prerequisite
uv --version          # >= 0.4.0
python3 --version     # >= 3.13
claude --version      # any recent version
peon status           # optional
```

## One-time setup steps

### Worker permissions

Claude background workers use Claude's configured permissions. You can run
cw without accepting the bypass-permissions disclaimer. Check that your
settings allow the operations you want unattended workers to perform.

### Verify with `cw doctor`

After installation, run `cw doctor` to confirm your environment is ready:

```
cw doctor
```

Expected output for a healthy setup:

```
  [OK]   bypass-disclaimer — accepted
  [OK]   claude-version — 2.1.150 (Claude Code)
  [OK]   codex-capability — codex binary not found; not required: no configured lane routes to Codex
  [WARN] daemon-reachable — roster.json not found at ... — daemon not started?
```

A `[WARN]` or `[FAIL]` line names what to fix. [Doctor checks](#doctor-checks)
explains each line.

## Installation

### From GitHub (recommended)

```bash
uv tool install "claude-workspace[mcp] @ git+https://github.com/mattwwarren/claude-workspace.git"
cw skills install
```

The wheel carries cw's skills, commands, subagents and helper scripts as package data. `uv tool install` installs only the CLI; `cw skills install` copies the rest into `~/.claude/`. No clone is needed.

To pin a release, set `CW_TAG` to a tag whose release notes include `cw skills install`.

```bash
uv tool install "claude-workspace[mcp] @ git+https://github.com/mattwwarren/claude-workspace.git@${CW_TAG:?Set CW_TAG to a release tag that includes cw skills install}"
cw skills install
```

### Release path: `cw skills install`

`cw skills install` copies the files packaged in the installed cw into `~/.claude/`: `commands/<name>.md`, `agents/<name>.md`, every file of `skills/<name>/`, and `scripts/` (including `utils/`). Commands and agents whose frontmatter carries `project-scope: true` (`ship-it.md`, the `spike-isolated` agent) and the scripts in `scripts/excluded-scripts.txt` are never installed. It never writes `~/.claude/settings.json` or `settings.local.json`, and it always targets `~/.claude` (`CLAUDE_CONFIG_DIR` is not read).

It prints one line per action (`wrote`, `pruned`, `replaced link ... (was <old target>)`, `backed up ... -> ...`) and a summary: `cw <version> -> <dir>: <W> written, <U> unchanged, <P> pruned, <R> refused`. Re-running it is safe; files already identical are left alone.

Ownership is the same record `scripts/install-skills.sh` keeps, `~/.claude/.cw-skills-manifest`, plus a receipt, `~/.claude/.cw-skills-receipt.json`, with the cw version and a sha256 for every file cw wrote. Then:

- A file cw wrote and nobody changed is upgraded in place. A file that differs from what cw last wrote (a hand edit), or a file, directory or symlink cw did not create, is **refused**: it is left untouched, the rest still installs, the refusal is printed on stderr, and the command exits 1.
- `--force` overwrites or removes refused paths, and first saves each current copy under `~/.claude/.cw-skills-backups/<UTC stamp>/<path>`. The one refusal `--force` does not override is a path below a symlinked directory (for example `~/.claude/scripts/utils` linked elsewhere): remove the link and re-run. A symlinked top-level root (`~/.claude/commands` into `global-claude`) is followed.
- Files cw no longer ships are pruned only when the manifest owns them and they are unmodified. An edited orphan is refused and kept on record. Foreign files (`peon-ping-*`, `wiki-*`, `superpowers/*`, your own agents and scripts) are never touched.
- Links left by a checkout install (below) are replaced with copies; the report names each link and its old target. The checkout itself is never written.

**Switching between the paths.** Running `scripts/install-skills.sh` after a release install turns the copies back into links. Any command or skill copy that differs from the checkout's, and any non-link orphan it prunes, is first saved under `~/.claude/.cw-skills-backups/` with a `WARNING: kept a copy of ...` line on stderr; a completed run removes the release receipt. Running `cw skills install` after a checkout install turns the links into copies. `uv tool uninstall claude-workspace` leaves the files in `~/.claude/` in place.

**Why package data.** The release path ships the skills inside the wheel rather than as a Claude Code plugin marketplace or a required clone. The wheel already exists and is versioned with the CLI, so the skills match the installed cw exactly and `cw doctor` can verify every file against it. A marketplace would be a second distribution channel and release process to keep in step with the CLI. A required clone leaves the CLI and the skills free to drift apart and makes every user keep a checkout they never edit. Live edits to the skills remain the contributor path (a checkout plus `install-skills.sh`).

**Sentinel helpers.** The `cw-followup` parser and `cw-validate-result` validator run with the Python interpreter that has cw installed. After a `uv tool install`, use these commands from any directory.

```bash
"$(uv tool dir)/claude-workspace/bin/python" "$HOME/.claude/skills/cw-followup/scripts/parse_sentinel.py" --help
"$(uv tool dir)/claude-workspace/bin/python" "$HOME/.claude/skills/cw-validate-result/scripts/validate_sentinel.py" --help
```

Nothing is installed automatically on `uv tool install`, `cw init`, `cw doctor` or dispatch; run `cw skills install` after each install or upgrade.

### From Local Clone

```bash
git clone https://github.com/mattwwarren/claude-workspace.git
cd claude-workspace
./scripts/install.sh
```

The install script runs `uv tool install --force --reinstall --no-cache "claude-workspace[mcp] @ file://$PROJECT_DIR"`, making `cw` globally available, and then syncs cw's bundled skills, commands, and helper scripts into `~/.claude/` via `scripts/install-skills.sh`. It percent-encodes `$PROJECT_DIR` first, since a space (and `%`, `#`, `?`) is URL-significant inside a PEP 508 requirement; the older `--from "$PROJECT_DIR"` form is not used because uv >= 0.11 rejects it when the requirement also names the `[mcp]` extra (#2186).

### Contributor path: how skills/commands/scripts stay in sync

This section covers a checkout install (`scripts/install.sh` or `scripts/install-skills.sh`). `~/.claude/skills/<name>`, `~/.claude/commands/<name>`, and `~/.claude/scripts/<name>` are **symlinks** into this checkout's `.claude/` tree, not copies — one copy of each file exists on disk, so drift between the two trees is structurally impossible.

Relinks are atomic (#3662): the installer builds each new link under a hidden `.<name>.cw-tmp.<pid>` name beside the destination and renames it over the old one, so the path is never absent mid-install. A link that already points at the right target is left untouched. A real directory at a skill destination (the migration case) is still removed first. Skill-directory repoints need a rename that does not follow a symlink (`mv -T` on GNU, `mv -h` on BSD); the installer probes for one, and on a host with neither it falls back to the older `rm -rf` plus `ln -s`.

The fences that resolve `gate_key.py` call `cw resolve-installed`, which polls for up to 10 s (override with `--wait-s` or `CW_RESOLVE_INSTALLED_WAIT_S`) and accepts only a non-empty regular file. Its stderr names each candidate's state (absent, dangling with its target, empty, git in flight). The cause of the 2026-11-14 transient gaps is not established; these changes narrow the window and make the next occurrence self-explaining, and do not claim to fix the root cause. After upgrading cw, run `cw resolve-installed` once; `No such command` means reinstall cw.

Scripts are linked **per file** (including `utils/` and the `review_monitor_lib/` package behind `review_monitor.py`), never per directory: `~/.claude/scripts/` is typically the `global-claude` checkout's own `scripts/` directory, which also holds scripts that exist only there (`generate_handoff.py`, `session_complete.py`, ...), and those must keep working. Only the scripts this repo tracks under `.claude/scripts/` are cw's to install — the ones its commands invoke (`prep_pr_state.py`, `prep_pr_finalize.py`, `review_monitor.py`, `post_review.py`, ...). `check_imports.py` is this repo's CI gate and is skipped via `scripts/excluded-scripts.txt`. Commands and agents are skipped by their own frontmatter instead: a file whose first line is `---` and which carries a `project-scope: true` line before the closing `---` is never installed globally (`ship-it.md`, the `spike-isolated` agent). Both installers and `cw doctor` read the key the same way.

**If `global-claude` still tracks a copy of a cw-owned script** (the #2090 incident: its `prep_pr_state.py` was three versions behind this repo's and silently lacked `/prep-pr`'s `gate-timeout` subcommands), the installer replaces that regular file with the symlink and lists it under `scripts replaced` in its summary. Finish the hand-over in `global-claude` so the symlink stops reading as a modified tracked file: `git rm --cached scripts/<name>` and add `scripts/<name>` to the cw block of its `.gitignore`, exactly as was done for the commands cw owns.

Re-running `scripts/install-skills.sh` (directly, or via `./scripts/install.sh`) migrates an existing copy-based install automatically: a stale regular file or directory at the destination is replaced with a symlink, and a symlink already pointing at the wrong target is repointed. No manual `rm` is required. For commands and skills, a copy that differs from the checkout's (for example a hand-edited copy from `cw skills install`) is first saved under `~/.claude/.cw-skills-backups/<UTC stamp>/` with a `WARNING: kept a copy of ...` line on stderr, and so is any real command, skill or script the run prunes; an identical copy is simply replaced. For scripts, a replaced copy whose bytes differ from cw's source is kept beside the link as `<name>.pre-symlink.bak` and named in the summary; a byte-identical copy is simply replaced.

The installer also prints an immediate `WARNING:` to stderr, at the moment it makes that backup, naming the replaced file and the backup path — not just at the end-of-run summary — so machine-local edits don't go unnoticed. Machine-local `review_monitor.py` config (its `CANONICAL_REPO_PATHS` dict) can be restored after such a replacement via the `CW_CANONICAL_REPO_PATHS` JSON env var (e.g. `CW_CANONICAL_REPO_PATHS='{"owner/repo": "/path/to/canonical/clone"}'`) instead of hand-editing this repo's tracked copy.

**Trade-off, stated plainly, not as a free win:** once installed as a symlink, an "edit to a local skill" *is* an edit to this repo's working tree. It shows up in `git status`, can be committed from any directory, and can be clobbered by a `git checkout`, `git stash`, or branch switch performed in this repo. Dispatched (`cw`-spawned) workers are unaffected — they resolve skills from their own worktree's committed state — but any interactive session running elsewhere sees uncommitted edits to this checkout live.

Agents (`~/.claude/agents`) are unaffected by this — they are still copied (not symlinked), and on a typical setup the destination itself is a symlink into the `global-claude` repo. That layout is unchanged and out of scope for this doc.

Because agents are copied rather than symlinked, `install-skills.sh` guards against silently clobbering a hand-edit: it keeps a baseline shadow copy of each agent file at `~/.claude/.cw-agents-baseline/`, and refuses (non-zero exit, naming the file and both paths) to overwrite a destination that diverges from both the source and that baseline. Pass `--force` to overwrite anyway.

### For Development

```bash
git clone https://github.com/mattwwarren/claude-workspace.git
cd claude-workspace
uv sync --locked --dev --extra mcp   # Install dependencies, incl. the mcp extra
uv run cw --help           # Run without global install
```

Use this exact command, not a bare `uv sync`. `uv sync` is exact: it removes any package the lock does not list, and without `--extra mcp` that includes the `mcp` extra itself. A venv left behind by a bare sync (or one that predates an `mcp` version bump) then fails `mypy` with `[arg-type]` errors that CI never sees. `--locked` makes the command fail rather than rewrite a stale `uv.lock`. `--dev` is the default and is kept only so the command is identical to CI's install step and to gate 2 in `CLAUDE.md`. Anything you installed by hand with `uv pip install` is still removed.

If you opt into the pre-push `diff-cover` hook, the push can lose its ssh connection while the roughly 13-minute hook run is in progress (#3222). Keep the connection alive with a `Host github.com` stanza in `~/.ssh/config` that sets `ServerAliveInterval 20` and `ServerAliveCountMax 6`, or set `GIT_SSH_COMMAND` to `ssh -o ServerAliveInterval=20 -o ServerAliveCountMax=6` for one push. Project `/ship-it` sets this itself when nothing else configures ssh. See the CLAUDE.md "Quality Gates" section for details.

### Upgrading

If you upgrade from a release older than v1.132.0, your session state is from before
schema v22. Read [Upgrading session state from before v22](dispatch-runbook.md#upgrading-session-state-from-before-v22)
before you run the commands below, because it starts by stopping every writer. After the
upgrade, `cw migrate-sessions` lists the legacy interactive sessions to retire without
changing anything, and `cw migrate-sessions --confirm <digest>` retires them. While such
rows remain, cw warns `State v22 dropped N legacy USER sessions` and refuses to save the
session state. If there are none, the preview prints
`No legacy interactive sessions to retire.`

```bash
# From GitHub (latest)
uv tool install --force "claude-workspace[mcp] @ git+https://github.com/mattwwarren/claude-workspace.git"
cw skills install

# From local clone
cd claude-workspace
git pull
./scripts/install.sh
```

`uv tool install --force` and `uv tool upgrade` update only the CLI. After a GitHub upgrade, run `cw skills install` to refresh `~/.claude/` from the new release.

**If `cw skills install` refuses files.** It exits 1 and prints `refused <path>: <reason>` for each. Everything else was installed, but the refused paths still hold the old copies. Look at them first. To replace them, run `cw skills install --force`, which saves each current copy under `~/.claude/.cw-skills-backups/<UTC stamp>/`. Copy any edits you want to keep back from there. `--force` does not override `parent directory is a symlink`: remove the link and run the command again.

**Upgrading an install that has no manifest (v1.0.0).** The v1.0.0 `scripts/install-skills.sh` copied the commands and recorded nothing, so `cw skills install` refuses each changed one as `not installed by cw` (ten commands). `--force` replaces them. Four v1.0.0 files in `~/.claude/commands/` remain: `pull-and-execute.md`, `queue-debt.md` and `queue-plan.md` are no longer shipped, and `ship-it.md` is now project-scoped and never installed globally. No manifest lists them, so neither the installer (with or without `--force`) nor `cw doctor` changes or reports them. A checkout upgrade (`./scripts/install.sh`) leaves them too. Delete the ones you did not write or want to keep.

An upgrade keeps an explicit `pr.auto_merge` setting. A repository with no such key still
allows arming auto-merge, so add `pr.auto_merge: false` where a person should merge.

`cw init --remove` undoes one project's setup. It does not uninstall cw.

### Roll back to an older version

An older cw is not guaranteed to read the session and queue state that a newer one wrote.
It can fail to load it, or drop fields when it saves. The further back you go, the higher
the risk. Before you start, read the downgrade warnings in the
[CHANGELOG](../CHANGELOG.md) for every release newer than your target.

1. Stop dispatch. Finish or cancel every ticket that a stop is holding, and every running
   ticket. `cw dev-queue tasks --status running` must list no task on any client. Then
   stop every process that writes cw's state, including `cw dev-queue serve` and a
   supervisor, and confirm that each one exited.
2. Back up the state directory, `~/.local/share/cw`, or `$XDG_DATA_HOME/cw` if you set
   that variable.
3. Edit `~/.config/cw/clients.yaml`, because an older cw rejects keys it does not know:
   - Below 1.134, remove `finalize_gate` where it is set directly on a client. The same
     key on a lane still loads in 1.133.
   - Below 1.133, also remove `impl_gate`, `review_gate` and `worktree_setup`.
4. Install the earlier release:

   ```bash
   uv tool install --force "claude-workspace[mcp] @ git+https://github.com/mattwwarren/claude-workspace.git@${CW_TAG:?Set CW_TAG to the earlier release tag}"
   ```

   Then install its skills. For v1.122.0 or later, run:

   ```bash
   cw skills install
   ```

   Below v1.122.0 there is no `cw skills install`, and the command above did not change
   `~/.claude/`. Use that release's `scripts/install-skills.sh` instead. First move aside
   what the newer cw installed, because the old script can leave newer files in place,
   delete them without a backup, or write through links into another checkout. This moves
   only the paths listed in cw's manifest, along with the manifest and the receipt:

   ```bash
   (
     set -eu
     cd ~/.claude
     saved="$HOME/.claude/.cw-rollback-$(date +%Y%m%dT%H%M%S)"
     mkdir "$saved"
     if [ -f .cw-skills-manifest ]; then
       while IFS= read -r entry; do
         [ -e "$entry" ] || [ -L "$entry" ] || continue
         mkdir -p "$saved/$(dirname "$entry")"
         mv "$entry" "$saved/$entry"
       done < .cw-skills-manifest
       mv .cw-skills-manifest "$saved/"
     fi
     if [ -f .cw-skills-receipt.json ]; then mv .cw-skills-receipt.json "$saved/"; fi
     echo "moved cw's files to $saved"
   )
   ```

   The old script can still overwrite or delete a command, skill or agent of your own that
   has the same name as one it ships, and the block above does not move those. Copy
   `~/.claude/commands`, `~/.claude/skills` and `~/.claude/agents` somewhere safe first.

   Then clone the earlier release and run its script:

   ```bash
   git clone --branch "${CW_TAG:?Set CW_TAG to the earlier release tag}" https://github.com/mattwwarren/claude-workspace.git "$HOME/cw-$CW_TAG"
   "$HOME/cw-$CW_TAG/scripts/install-skills.sh"
   ```

   If the script refuses to overwrite a modified agent, save that file first, then run the
   script again with `--force`.

   Keep that clone: from v1.25.0 the script links into it instead of copying. It installs
   only what that release's script covered; v1.0.0 installs slash commands only. Do not
   run `scripts/install.sh`, which also reinstalls cw. When you upgrade again,
   `cw skills install` may refuse copies the old script wrote; `--force` saves each one
   and replaces it.

5. Below 1.133, check the merge setting and the repository's protection again. Those
   versions do not apply `pr.auto_merge: false` from the pull request's base branch the way
   1.133 does.

## Post-Install Setup

### 1. Verify Installation

```bash
cw --version    # Should print version
cw --help       # Should show available commands
```

### 2. Add Your First Project

```bash
cw init my-project --path /path/to/your/repo --branch main --no-auto-merge --no-onboarding
```

This adds the project to `~/.config/cw/clients.yaml` and writes
`.claude/project-config.yaml` in the repository with `pr.auto_merge: false`, so a person
merges each pull request. Run `cw init` with no arguments to be asked for the values
instead.

- `--auto-merge` writes `true` instead. It first verifies who can merge and whether
  auto-merge is off for open pull requests.
- A setting that is already in the repository is never overwritten. If the config file
  exists without the `pr.auto_merge` key, cw leaves it alone, and arming auto-merge stays
  allowed there.
- To undo the setup, preview it and then run it:

  ```bash
  cw init my-project --remove --dry-run
  cw init my-project --remove
  ```

  This also deletes a `project-config.yaml` that setup wrote. If a person should keep
  merging, restore that file afterwards.

#### Optional agent onboarding

`--no-onboarding` skips four steps. Without the flag, `cw init` runs all of them:

- **MCP servers** (`.mcp.json`) — merges `cw-queue-events` and `cw-pr-events`
  entries so background agents receive queue and PR events via MCP.
  The files `config/cw-queue-events.mcp.json.example` and
  `config/cw-pr-events.mcp.json.example` are templates for wiring outside
  `cw init` (the orchestrator copies them); `cw init` generates these entries
  automatically.
- **Bash allowlist** (`~/.claude/settings.json`) — adds `"Bash(cw:*)"` to
  `permissions.allow` so agents can call `cw` commands without prompting.
  Operators who prefer a narrower allowlist for an orchestrator session can
  list read-only verbs individually instead; the per-verb list (and the
  state-changing verbs deliberately left off it) is in
  [`docs/dispatch-runbook.md`](dispatch-runbook.md#orchestrator-permission-allowlist).
- **SessionStart hook** (`<workspace>/.claude/settings.json`) — adds
  `cw orchestrate status --json || true` so each new Claude session sees the
  current dispatch state.
- **CLAUDE.md snippet** (`<workspace>/.claude/CLAUDE.md`) — appends a brief
  `<!-- cw-onboarding -->` section documenting the MCP channels and `cw schema`
  usage. When `cw schema list` is unavailable the snippet is still written but
  the schema-specific lines are omitted.

All four steps are idempotent — re-running `cw init` or `cw init --onboard-only`
is safe.

The steps are optional. Without the allowlist entry, a headless worker may be denied `cw`
calls, unless your own Claude settings allow them. To run only these steps for a project
that is already registered, use `cw init <client> --onboard-only`.

### 3. Enable Shell Completion

```bash
# Bash (~/.bashrc)
eval "$(_CW_COMPLETE=bash_source cw)"

# Zsh (~/.zshrc)
eval "$(_CW_COMPLETE=zsh_source cw)"

# Fish (~/.config/fish/config.fish)
_CW_COMPLETE=fish_source cw | source
```

### 4. Check your installation

```bash
cw doctor
```

Check that `skills-commands-drift` reports a match.

### 5. Read the Operator Guide

```bash
cw guide
```

Prints the built-in operator guide — how to drive a sprint with cw
(dev-queue dispatch, monitoring, and follow-up).

## File Locations

| File | Location | Purpose |
|------|----------|---------|
| Client config | `~/.config/cw/clients.yaml` | Project definitions |
| Orchestrator config | `~/.claude-workspace/orchestrator.yaml` | Dispatch-loop tuning (created with defaults on first run) |
| Session state | `~/.local/share/cw/sessions.json` | Active session tracking |
| Dev-queue state | `~/.local/share/cw/dev_queue.json` | Orchestrator ticket queue |
| Event inbox | `~/.local/share/cw/events/inbox.jsonl` | Orchestrator event bus (prune with `cw event prune`) |
| Event history | `~/.local/share/cw/history/` | Session event log |
| Daemon roster | `~/.claude/daemon/roster.json` | Claude-owned registry of `claude --bg` workers |

The `~/.config/cw/` and `~/.local/share/cw/` paths respect `XDG_CONFIG_HOME`
and `XDG_DATA_HOME` if set; `orchestrator.yaml` is always at
`~/.claude-workspace/`.

## Configuration Reference

See [config/CONFIG_REFERENCE.md](../config/CONFIG_REFERENCE.md) for all configuration options.

### Minimal Configuration

```yaml
clients:
  my-project:
    workspace_path: /home/user/projects/my-project
```

### Full Configuration

```yaml
clients:
  my-project:
    workspace_path: /home/user/projects/my-project
    default_branch: main
```

## Doctor checks

What each line of `cw doctor` means.

- `bypass-disclaimer` reports the current setting. A warning indicates a settings file that cw could not read or parse.
- `[OK] claude-version` — `claude` binary found and responsive.
- `[OK/WARN/FAIL] codex-capability` — probes `codex --version`. A missing binary is `[FAIL]` only when a configured lane routes to Codex: a pipeline stage whose executor `backend` is `codex`, or, under `review.convergence: clean`, a confirm round that resolves to `codex` (`review.confirm_backend: codex`, or unset on a claude-native REVIEW lane). Otherwise it reads `[OK]`: no lane stage needs Codex. This check does not cover the outbox drain, which still needs `codex` when `bindings.tickets` posts through a codex MCP server. An installed `codex` whose version check fails or times out is `[WARN]`, routed or not. To fix a `[FAIL]`, run `npm install -g @openai/codex` or move the named lanes off Codex.
- `[WARN] daemon-reachable` — the Claude native daemon has not been started yet; this resolves automatically when `cw` first spawns a worker session.
- `[OK/WARN] skills-commands-drift` — on a local checkout, repo-tracked `.claude/skills`/`.claude/commands`/`.claude/scripts` files compared against `~/.claude`; `[WARN]` means at least one tracked file is missing, content differs, or its `~/.claude` counterpart is a symlink pointing somewhere other than this checkout. A `differ` on `.claude/scripts/prep_pr_state.py` is the #2090 shape: a stale copy of a cw-owned script at `~/.claude/scripts/` — re-run `scripts/install-skills.sh`. On a git or registry install there is no checkout, so the check compares every file packaged in the installed cw (commands, agents, skills and scripts) byte for byte with `~/.claude/`, names links into a checkout whose version differs from the installed cw, and names files from an earlier `cw skills install` that cw no longer ships. `[WARN]` names what differs and ends `Run: cw skills install`, or `Run: cw skills install --force` with the refused files and the reason when a plain install would refuse a drifting file; a refusal under a symlinked parent directory is called out separately, because `--force` does not override it. `[OK]` reads `<N> of <N> shipped files match installed cw <version>`.
- `[OK/WARN] cw-deps-drift` — for an editable install, compares the installed version of each package declared in `[project.optional-dependencies]` (`mcp`, `starlette`, `uvicorn`) against the pin in the source tree's `uv.lock`. `[WARN]` names each package that differs (`mcp 1.27.1 installed != 2.1.1 locked (extra mcp)`) and the fix, `uv tool install --reinstall -e '<source path>[mcp]'` (the command lists every extra still in use, since the reinstall replaces the tool environment). An extra whose packages are not installed is skipped, as is a registry install or an unreadable `pyproject.toml`/`uv.lock`; only drift warns.
- `[OK/WARN] agent-spec-drift/<client>` — per-client reviewer agent-spec resolution (repo-local / global fallback / absent); `[WARN]` names any reviewer role with no usable spec.
- `[OK/WARN] dispatch-loop-code` — compares the code identity (package version and checkout commit) that the running `cw dev-queue serve` loop recorded at start with the current checkout; `[WARN]` means the loop predates the checkout, so restart `cw dev-queue serve` (a `serve --supervised` loop is restarted by its supervisor at the next idle tick once the new code passes its import check; if the warning persists, read the supervisor's stderr). No lock holder recorded, or a loop that started before this check existed (identity unknown), is `[OK]`. The check compares the checkout HEAD only, does not see a `serve --force` loop (it records nothing), and silence is not proof the loop is current.
- `[OK/FAIL] harness-capabilities/<client>/<lane>/<backend>` — one line per (client, lane, backend): the stages the lane routes to that backend beside what the backend declares (RFC 0019 H1, #3708), and the tickets binding's reach (`reachable`, `unreachable`, `unbound`, `unknown`, `not needed` (which a codex FINALIZE stage reads, as it works from the ticket snapshot), plus the tool-name check where tools are declared; RFC 0019 H2b, #3744). `[FAIL]` means a routed stage is undeclared (the executor stage pre-flight parks it `stage_unsupported`, RFC 0019 H2, #3709) or the client opted into `bindings.tickets.preflight` and the dispatch tick would park the row (`binding_unreachable`, `binding_unbound`, `binding_tool_missing`). Declaration-only: auth, env and headless load unverified. When a worker profile resolves for the lane, the row also names the profile's reach on that backend (`profile applied`, `profile partly applied (not narrowed: <categories>)` or `profile not supported`) and the extras it cannot honour; that clause is a declared ability to narrow, never a record of what a spawn narrows, and it never changes the row's OK or FAIL. On a narrowable row it also lists each unresolved server or plugin, or says `profile not applied` with the cause, as checked from the main checkout. When the operator settings a claude-native spawn narrows from cannot be read, the clause reads `profile partly applied (not narrowed: skills)` and adds `settings read failed: <path>: <reason>`. It replaces the retired `tracker-mcp/<client>/<lane>/<backend>` rows.
- `[FAIL] base-backend/<client>/<lane>` — one line per (client, lane) with a live row carrying a `base_branch` that the lane routes to a backend that does not deliver it (RFC 0020 A1, #3781). The pre-flight would park such a spawn `base_unsupported_backend`. Route those stages to claude-native or codex, or re-add the ticket without a base.
- `[OK/WARN] epic-base/<client>/<branch>` — one line per live epic base (RFC 0020 B4, #3786): the three-dot diff size against `epic.max_diff_lines` (`OVER` and `[WARN]` when strictly above; no ceiling is reported as such), the age of the oldest unlanded commit, and a merge probe of the default branch into the epic (`[WARN]` on `conflict`). It reads only the local `origin/*` refs, so figures are as of the last fetch and nothing is fetched; an unresolvable ref or failed git call reads `unknown (<reason>)` and never fails the run. At most 8 bases and 15 s of git time per run; the rest say `not measured`. A child PR awaiting a required review on that base adds `[WARN]` naming the likely branch-protection requirement; cw never changes repository settings and never approves.
- `[OK/WARN] codex-fix-loop/<client>/<lane>` — effective codex fix-loop state and its source (`lane` or `global default`) for each lane with a codex review executor; `[WARN]` means the loop is on.
- `all-codex-lane/<client>/<lane>` — retired by RFC 0019 H2b (#3744). Its `[WARN]` (an all-codex lane, RFC 0018 D1 #3064, in clean mode with REVIEW present and `review.confirm_backend` unset: the confirm round defaults to `claude -p`, so the lane needs the `claude` binary on `PATH` and a Claude login; set `review.confirm_backend: none` or `codex` for a Claude-free lane) now rides the lane's `review-convergence/<client>/<lane>` row.
- `[OK/WARN/FAIL] review-convergence/<client>/<lane>` — listed only for clients on `review.convergence: clean` (absence means blocking mode). `[OK]` means the lane's REVIEW backend (claude-native, codex or opencode) writes the convergence ledger; `[FAIL]` means the backend is an unrecognized string that dispatch cannot resolve, so its tickets cannot converge (the removed `local` backend no longer loads, #3995); `[WARN]` means the lane's `pipeline.stages` omits `review`.
- `[OK/WARN] stop-hook-scope` — looks for a `cw signal-stop` Stop hook in `~/.claude/settings.json` or `~/.claude/settings.local.json`; `[WARN]` names the file, the `hooks.Stop` coordinates and the exact line to delete, or names a settings file it could not read or parse (invalid UTF-8, malformed JSON, not a JSON object, an unreadable path). `bypass-disclaimer` reads the same `~/.claude/settings.json` through the same defensive reader, so a broken settings file surfaces as two `[WARN]` lines naming it rather than a crash, and every other check still reports.
- `[OK/WARN] worker-tmpdir-scope` — for each live cw daemon worker, checks that its effective TMPDIR is under its own worktree (#2672). It reads the `env.TMPDIR` that cw writes into `<worktree>/.claude/settings.local.json` first; such a worker is counted as "configured", not verified, because a settings env is applied in-process and is not visible in `/proc`. Otherwise it reads the worker's exec-time `/proc/<pid>/environ`, guarded by the roster's `procStart` and keeping only the TMPDIR value. `/proc` verification is Linux-only; elsewhere, and when `/proc` cannot be read, a worker is "unverifiable", which is not a warning. `[WARN]` names up to five workers with a foreign or unset TMPDIR, and is fixed by re-spawning the session through cw. After upgrading, the supervisor must be restarted before the spawn env's neutral `~/.cw/tmp` replaces the TMPDIR it was seeded with.
- `[OK/WARN/FAIL] worker-tmp-fallback` — reports the shared `~/.cw/tmp` fallback mount's free GB and inodes against the `disk_pressure_*` thresholds (`FAIL` on a shortfall), its tree size, and the last retention run with the `/proc` guard state and the count of unreadable processes (`WARN` only when retention is enabled and that run failed). See the dispatch runbook's "Fallback tmp retention" section (#2682).
- `[OK/WARN] commit-hook/<client>` — listed only for clients whose `.pre-commit-config.yaml` declares a commit-stage hook (a hook that is not `manual`- or `pre-push`-only; remote hooks inherit `default_stages`, so a manifest hook that is pre-push-only upstream may be over-reported). `[OK]` means an executable `pre-commit` hook exists where git resolves hooks. `[WARN]` means `git commit` would run no checks, in the main clone or any worktree cut from it: no executable hook (fix: `pre-commit install --hook-type pre-commit` in the clone), a `core.hooksPath` pointing at a directory with no hook (`pre-commit install` refuses while it is set; fix: `git config --unset core.hooksPath`, or unset it in your global config), a hook that is not executable (`chmod +x`), or a hook recording an `INSTALL_PYTHON` that no longer exists, typically one installed from a deleted worktree's venv (for the `pre-commit` hook; other hooks are covered by `hook-install-python/<client>`) (commits fail with "`pre-commit` not found" unless `pre-commit` is on `PATH`; re-run the install from a live environment). Read-only. The check inspects the shared clone only: a relative `core.hooksPath` resolves from each worktree's own root and is not verified per worktree. `cw dev-queue status` prints the same warnings in a text-only `Commit hooks:` block (a short per-call timeout and a total budget bound it, and a git failure or timeout is not shown there; `--json` is unchanged).
- `[WARN] hook-install-python/<client>` — a hook of any name in the shared hooks directory (the pre-push hook included, whether or not the repo declares commit-stage hooks) records an `INSTALL_PYTHON` that either lies inside one of the client's dispatch-worktree bases (it was installed from a dispatch worker, and every worktree's git runs that worker's venv until the worktree is cleaned up and the hook breaks; the comparison is lexical, so a venv `python` symlinked to the system interpreter is still flagged) or is not an executable file (missing, or a dead path). A non-executable `pre-commit` hook is reported here alongside `commit-hook`'s "not executable" warning. A `pre-commit` hook whose missing interpreter `commit-hook/<client>` already reports as stale is not repeated here. Fix: remove the hook (`rm <script>`) or reinstall it from the main checkout with `pre-commit install --hook-type pre-commit`. The pre-push diff-cover hook is opt-in (`pre-commit install --hook-type pre-push`); a plain `pre-commit install` no longer installs it (#3076). Read-only; listed only when something is flagged.
- `[WARN] outbox-undelivered/<client>/<entry>` — one line per comment still in the outbox in state `pending`, `claimed`, `unverified` or `failed`, with its client, ticket, age since it was queued, and record and body file paths. Every client directory on disk is read, including disabled and unconfigured ones. A record cw cannot parse, or one written by a newer cw, reads `unreadable outbox entry`; a missing or damaged body is marked `(unreadable)`; a directory that cannot be listed gets its own line. A later release removes the outbox, so post or drop these first (see the dispatch runbook's "Outbox drain" section). Read-only; nothing is listed when there is nothing undelivered (#4607).
- `[OK/WARN] spared-unrecorded-workers` — lists daemon roster workers that no cw session names, whose `startedAt` is at least 180 s old, and that the leaked-worker sweep spares because they are not evidenced orphaned (cwd outside every configured client's cw worktree base, a removed client or changed `worktree_base`, or an unreadable `clients.yaml`) (#3257). `[WARN]` names up to five, each with its short id, cwd and the remedy `claude stop <short_id>`; a hand-launched non-cw `claude --bg` worker also appears and can be ignored. Workers with no `startedAt` are not listed. `[OK]` when there are none or the roster cannot be read. Read-only; no `--reap` selector acts on it.
- `[WARN] repo-bare/<client>` — `core.bare=true` is set in the repo config of a client checkout that has a working tree. `git status` then fails with "this operation must be run in a work tree", the dispatch loop's auto fast-forward of `main` stalls, and the freshness gate trips. Fix: `git -C <repo> config core.bare false`. A genuine bare clone (no `.git` entry) is not flagged. Read-only.

cw's Stop hook is **worktree-scoped**: `cw` injects it into `<worktree>/.claude/settings.local.json` before each spawn, alongside the `cw-context.json` the hook reads. Never add it to `~/.claude/settings.json` — a user-level copy runs on every turn of every Claude session on the machine, cw-managed or not, and costs an interpreter start each time (#2226). No cw install path writes it there; `stop-hook-scope` exists to catch one that arrived some other way.

## Troubleshooting

### A ticket looks stuck

```bash
cw doctor
cw dev-queue show <ticket-id> -c <client>
```

`cw dev-queue show` prints the ticket's row and the commands that can act on it. Then
find its status in the [dispatch runbook](dispatch-runbook.md#5-handle-gates-by-sentinel-status).

### `cw: command not found`

The `uv tool install` bin directory is not in your PATH.

```bash
# Check where uv installs tools
uv tool dir

# Add to PATH (bash/zsh)
export PATH="$HOME/.local/bin:$PATH"
```

### `No module named 'cw'`

The package wasn't installed correctly. Reinstall:

```bash
uv tool install --force "claude-workspace[mcp] @ git+https://github.com/mattwwarren/claude-workspace.git"
```

### `ModuleNotFoundError` after pulling new dependency-adding source changes

If `cw` is installed via `uv tool install` (editable/local source), the tool's
own venv is not automatically re-synced when the source `pyproject.toml`
gains a new runtime dependency — only the next `uv tool upgrade` or
`--reinstall` picks it up. Merging a PR that adds a dependency can therefore
break every `cw` invocation, including a running `cw dev-queue serve` loop,
until you run:

```bash
uv tool upgrade claude-workspace
# or
uv tool install --reinstall claude-workspace
```

`cw doctor` flags this drift (`cw-deps` check) by comparing declared
dependencies in `pyproject.toml` against installed distributions, before it
manifests as a crash. The sibling `cw-deps-drift` check covers the optional
extras, where a package is present but at a version outside the `uv.lock` pin
(for example `mcp` 1.x after the lock moved to 2.x).

### `Python 3.13 required`

cw requires Python 3.13+. Install it via uv:

```bash
uv python install 3.13
```

### Daemon not starting

The Claude native daemon starts automatically when `cw` first spawns a worker
session. Verify liveness via:

```bash
claude agents --json   # lists running background sessions
```

If no workers appear after a dispatch, check that the `claude` binary is on
your `PATH` and check the permission settings for the launching account.

### Permission errors on `~/.config/cw/`

```bash
mkdir -p ~/.config/cw ~/.local/share/cw
```

## Uninstalling

```bash
# Remove the tool
uv tool uninstall claude-workspace

# Optionally remove config and state
rm -rf ~/.config/cw ~/.local/share/cw
```
