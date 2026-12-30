# Release rehearsal, 2026-12 (RFC 0026 A4)

This records a rehearsal of the published install, upgrade and rollback paths on cw
v1.136.0, and gives a go or no-go recommendation. It belongs to #4426.

**Status: worker run done, isolated-host run not started. Recommendation: NO-GO,
because evidence is missing.** See [Recommendation](#recommendation).

## Scope and versions

- **Candidate:** tag v1.136.0, which includes the rewritten README and recipes.
- **Older versions:** v1.132.1 is the main 1.x fixture. It is the last release before
  the merge default and the stage stops. v1.0.0 covers state migration. v1.133.0 is a
  rollback target.
- **Host:** Linux, uv 0.14.0, git 2.56.1, Python 3.13.18. Run on 2026-12-25.
- **Worker run:** commands only, in throwaway homes and repositories. No harness session
  ran, so no cell here says what a model does.
- **Isolated-host run:** needs a separate OS user, container or VM. A dispatched worker
  has none. Every cell that needs it is `untested`.

Differences from following the pages literally:

- The published install and upgrade commands name no version and install the main branch.
  They were not run. The documented `CW_TAG` form was used with v1.136.0.
- `~` was a throwaway home, so the rollback paths in `docs/INSTALL.md` were translated.
- The upgrade fixture was built three times. The first two had mistakes in the rehearsal
  scripts: a hand edit on a file that cw does not ship, and a wrong probe argument. Only
  the third is reported.
- Both rollbacks were run a second time, because the first pass to v1.133.0 skipped
  `cw skills install`. The home was reset from the step 2 backup. E20 and E21 report the
  second run.
- The upgrade did not write the client-level `finalize_gate`, `impl_gate`, `review_gate`
  and `worktree_setup` keys that the older versions reject. The rehearsal added them to the
  fixture by hand after the upgrade and before the step 2 backup (E20).

## Isolation

Every rehearsal command ran through this wrapper. `$RH` is a new directory under `/tmp`,
outside any repository. Outputs below show it as `$RH`.

```bash
H="$RH/homes/$1"; shift
cd "$RH/work"
exec env -i HOME="$H" PATH="$RH/bin:$H/.local/bin:/usr/bin:/bin" LANG=C.UTF-8 \
  XDG_CONFIG_HOME="$H/.config" XDG_DATA_HOME="$H/.local/share" XDG_CACHE_HOME="$H/.cache" \
  XDG_RUNTIME_DIR="$RH/run" TMPDIR="$RH/tmp" \
  UV_TOOL_DIR="$H/.local/share/uv/tools" UV_TOOL_BIN_DIR="$H/.local/bin" \
  UV_CACHE_DIR="$RH/uvcache" UV_PYTHON_INSTALL_DIR="$RH/uvpython" UV_NO_CONFIG=1 \
  GIT_CONFIG_GLOBAL="$H/.gitconfig" GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0 \
  GIT_CEILING_DIRECTORIES="$RH" "$@"
```

- **`claude` stub:** prints `0.0.0 (a4-stub)` for `--version`, exits 97 for anything else
  and logs its arguments. The log holds one distinct call, `claude agents --json`.
- **`gh` stub:** returns `[]` for `pr list`, returns a canned base branch for `pr view`
  when a probe sets one, and exits 1 otherwise. No request reached GitHub from cw.
- After each install, a check confirmed that cw's config, state, orchestrator and roster
  paths are under `$RH` ([E1](#evidence)).
- No server, supervisor or `pre-commit install` was started. The real files were not read
  to prove that they are unchanged, because that would itself read them.

## Matrix

`worked` means that the documented result was observed. `attempted_failed` means that a
documented step failed or did not have its documented effect. `untested` means not run.

| Id | Path | Run by | Outcome | Evidence or steps owed |
|---|---|---|---|---|
| fresh-wheel | Install from GitHub, then `cw skills install` | worker | worked | E1, E2, E3. `cw doctor` exits 1 on this host because Codex is absent (#4566) |
| fresh-clone | Install from a local clone | worker | worked | E4. Leaves a `cw-deps-drift` warning (#4368) |
| one-issue-commands | One issue, up to the live session | worker | worked | E5, E7. Needs `origin/HEAD` (E6, #4567) |
| one-issue-live | One issue, the five guided phases | isolated host | untested | `/guided-issue 123`, then `gh api repos/{owner}/{repo}/branches/main/protection` |
| queue-commands | Managed queue, the commands around a tick | worker | worked | E8, E9. No tick claimed a ticket |
| queue-live-tick | Managed queue, a tick that starts a worker | isolated host | untested | `cw dev-queue run --once -c demo --max-parallel 1` |
| connected-config | Connected dispatcher, the `.mcp.json` entries | worker | worked | E10. The entries parse and name real commands; nothing was started |
| connected-live-delivery | Connected dispatcher, servers and delivery | isolated host | untested | `cw queue-channel serve`, `cw pr-channel serve`, `cw dev-queue serve --supervised -c demo` |
| mixed-config | Mixed clients, effective stops per client | worker | worked | E11 |
| mixed-live-dispatch | Mixed clients, a stop held and released | isolated host | untested | `cw dev-queue run --once`, then `cw dev-queue approve 123 -c demo` |
| return-to-guided-commands | Return to guided work, the commands | worker | worked | E12 |
| return-to-guided-live | Return to guided work, the session | isolated host | untested | `/guided-issue 123` after `cw dev-queue cancel 123 -c demo` |
| upgrade-1.132.1 | Upgrade a customized v1.132.1 setup | worker | worked | E13, E14, E15, E16 |
| upgrade-1.0.0 | Upgrade a v1.0.0 setup | worker | attempted_failed | E17, E18, E19. Ten old commands stay (#4564); one step is not linked (#4565) |
| rollback-1.133.0 | Roll back to v1.133.0 | worker | worked | E20 |
| rollback-1.132.1 | Roll back to v1.132.1 | worker | worked | E16, E21 |
| rollback-1.0.0 | Roll back to v1.0.0 | worker | attempted_failed | E22. Step 4 cannot be followed (#4565) |
| deps-drift | The fix that `cw doctor` prints for `cw-deps-drift` | worker | attempted_failed | E23, #4368 |
| changelog-sync | `cw worktree changelog-sync` after a release cut | worker | attempted_failed | E24, #4563. A second branch shape worked (E25) |
| shipped-pr-freeze-repair | Automatic repair of a shipped pull request (#4385) | isolated host | untested | `cw dev-queue run --once -c demo` with a shipped row whose check is red |

## Supported combinations

Observed in this run, at command level only:

- cw v1.136.0 with uv 0.14.0, git 2.56.1 and Python 3.13 on Linux.
- An upgrade from v1.132.1 to v1.136.0, with no state migration.
- A rollback from v1.136.0 to v1.133.0 or v1.132.1.

Not shown: any harness (Claude Code, Codex or OpenCode), macOS, an upgrade from another
1.x release, or relaxing the stops with `cw guided offer`, `preview`, `apply` and `undo`.
For the harnesses, the
[B4 matrix](rfc-0026-b4-operator-delivery-2026-12.md#operator-exit-matrix) is unchanged,
and every live cell in it is still `untested`.

## Preservation

The v1.132.1 fixture, compared before and after the upgrade (E15):

- **Unchanged, byte for byte:** `clients.yaml` with its comment, lanes and gates,
  `orchestrator.yaml`, `~/.claude/settings.json` with custom `allow`, `deny` and `ask`
  rules and a user hook, both repository settings files, `.mcp.json` with a foreign server,
  the repository's git hook, `project-config.yaml` and the user's own command file.
- **Kept by refusal:** two shipped commands that were edited by hand. `cw skills install`
  names them and exits 1, as documented.
- **Pending work:** all four queue rows kept their status, priority, lane, stage, sign-off
  and finalize hold. The paused lane stayed paused. The first write added one row and
  changed no other.
- **Merge settings:** explicit `true` and `false` gave the same answer. One answer became
  stricter: where only the pull request's base branch says `false`, v1.136.0 refuses to arm
  auto-merge and v1.132.1 allowed it. A repository with no key, or no file, still allows
  arming.

Not covered: running or parked tickets, and live worktrees.

## Rollback

`docs/INSTALL.md`, "Roll back to an older version", checked against three targets:

- **v1.133.0:** rejects a client-level `finalize_gate`, as documented. After its removal
  the file loads and the lane-level key still applies. `cw skills install` then installed
  that release's files and refused the two hand-edited commands. It also removed the
  `guided-issue` skill, which v1.133.0 does not install (E20).
- **v1.132.1:** also rejects `impl_gate`, `review_gate` and `worktree_setup`, as
  documented. After their removal, the user files, the installed commands and the merge
  probes matched the pre-upgrade copies. The queue rows differed by the ticket added in
  between, and the state files by that ticket, two queue backups and the event inbox. The
  lane listing differed only in the age of the pause (E21). The base-branch merge setting
  stops applying again, which step 5 warns about.
- **v1.0.0:** `cw skills install` does not exist, so step 4 stops there. This version
  loaded the newer queue without an error, then dropped fields when it saved. The page
  warns about that.

## Evidence

The stamp names the version that ran. Outputs are shortened to the lines that matter.
Install commands show the release tag as `${CW_TAG}`; unless the block sets it, it was
the version in the stamp.

### E1: every cw path is inside the rehearsal directory

run 2026-12-25, cw v1.136.0

```sh
sh $RH/paths.sh
```

exit: 0

```text
cw.config.CONFIG_DIR=$RH/homes/fresh/.config/cw ok
cw.config.STATE_DIR=$RH/homes/fresh/.local/share/cw ok
cw.config.ORCHESTRATOR_CONFIG_DIR=$RH/homes/fresh/.claude-workspace ok
cw.native_daemon._ROSTER_PATH=$RH/homes/fresh/.claude/daemon/roster.json ok
```

The script imports `cw.config` and `cw.native_daemon` with the installed tool's Python,
prints their path constants and fails if one is outside `$RH`. The same check passed after
every later install, for all versions.

### E2: install from GitHub

run 2026-12-25, cw v1.136.0

```sh
export CW_TAG=v1.136.0
uv tool install "claude-workspace[mcp] @ git+https://github.com/mattwwarren/claude-workspace.git@${CW_TAG:?...}"
cw --version
cw skills install
cw skills install
```

exit: 0 (each command)

```text
Installed 1 executable: cw
cw, version 1.136.0
cw 1.136.0 -> $RH/homes/fresh/.claude: 100 written, 0 unchanged, 0 pruned, 0 refused
cw 1.136.0 -> $RH/homes/fresh/.claude: 0 written, 100 unchanged, 0 pruned, 0 refused
```

`cw guide` and both sentinel helper commands from `docs/INSTALL.md` also exited 0.

### E3: doctor on the fresh install

run 2026-12-25, cw v1.136.0
stubbed: claude

```sh
cw doctor
```

exit: 1

```text
  [WARN] claude-version — 0.0.0 (a4-stub) — upgrade to >= 2.1.139 for native-daemon dispatch
  [OK] skills-commands-drift — 100 of 100 shipped files match installed cw 1.136.0
  [FAIL] codex-capability — codex binary not found — install via npm install -g @openai/codex
status: problems detected
```

No other line was `[FAIL]`. The published prerequisites do not include Codex (#4566).

### E4: install from a clone

run 2026-12-25, cw v1.136.0
stubbed: claude (only doctor's version check, not shown)

```sh
git clone --branch v1.136.0 https://github.com/mattwwarren/claude-workspace.git
./scripts/install.sh
cw doctor | grep -E "cw-version|cw-deps-drift|skills-commands"
```

exit: 0 (the clone and the install)

```text
Installed! Run 'cw --help' to get started.
  [OK] cw-version — installed 1.136.0 matches source
  [WARN] cw-deps-drift — mcp 2.4.1 installed != 2.1.1 locked (extra mcp); starlette 1.11.2 installed != 1.1.0 locked (extra mcp); uvicorn 0.58.0 installed != 0.48.0 locked (extra mcp) — ...
  [OK] skills-commands-drift — 82/82 match
```

### E5: one issue, in a cloned repository

run 2026-12-25, cw v1.136.0
stubbed: gh

```sh
cw init demo --path $RH/repos/cloned/demo --branch main --no-auto-merge --no-onboarding
cat $RH/repos/cloned/demo/.claude/project-config.yaml
git worktree add $RH/repos/cloned/demo-123 -b dev/123
cw guided status 123 -c demo
```

exit: 0 (each command)

```text
Added client 'demo' to configuration.
Merge setting:
  wrote $RH/repos/cloned/demo/.claude/project-config.yaml: pr.auto_merge: false (a human merges)
pr:
  auto_merge: false
{
  "branch": "dev/123",
  "base": "main",
  ...
  "unreviewed_commits": 0,
  "next": "intake"
}
```

The keys and values match the recipe's example. Before the worktree existed, `next` was
`worktree`, as documented.

### E6: guided status without origin/HEAD

run 2026-12-25, cw v1.136.0
stubbed: gh

```sh
cw guided status 123 -c demo
git remote set-head origin --auto
cw guided status 123 -c demo
```

exit: 1, then 0 and 0

```text
Error: origin/HEAD is not set, so the base branch is unknown; run `git remote set-head origin --auto`
'origin/HEAD' is now created and points to 'main'
  "next": "intake"
```

This repository was made with `git init`, `git remote add` and `git push`, not
`git clone` (#4567).

### E7: undo the setup, and the merge setting it removes

run 2026-12-25, cw v1.136.0
stubbed: gh

```sh
cw guided undo 123 -c demo --dry-run
python3 ~/.claude/scripts/prep_pr_finalize.py check-automerge-allowed --repo-path $RH/repos/demo
cw init demo --remove --dry-run
cw init demo --remove
python3 ~/.claude/scripts/prep_pr_finalize.py check-automerge-allowed --repo-path $RH/repos/demo
```

exit: 0, 1, 0, 0, 0

```text
  "status": "preview",
false
Would undo the setup of 'demo':
Undid the setup of 'demo':
  delete: $RH/repos/demo/.claude/project-config.yaml
  delete: $RH/homes/fresh/.config/cw/clients.yaml
true
```

The last answer changes from `false` to `true`, which is what the recipe warns about.

### E8: managed queue commands

run 2026-12-25, cw v1.136.0

```sh
cw config concurrency get -c demo
cw config concurrency set ceiling=2 -c demo
cw config concurrency get -c demo
cw config concurrency clear ceiling -c demo
cw config stops -c demo
cw dev-queue add 123 -c demo
cw dev-queue cancel 123 -c demo
cw dev-queue remove 123 -c demo --all
cw lane resume demo default
```

exit: 0 (each command)

```text
Client demo configured ceiling: 1 (source: declared)
Client demo configured ceiling: 2 (source: override)
    before implementation: none (default)
    before review: none (default)
Enqueued 123 -> demo (priority=0)
Cancelled 123 in demo dev-queue.
Removed 123 from demo dev-queue.
Lane 'default' resumed for client 'demo'.
```

### E9: one tick on a paused lane

run 2026-12-25, cw v1.136.0
stubbed: claude, gh

```sh
cw lane pause demo default
cw dev-queue run --once -c demo --max-parallel 1 --no-auto-ff
cw dev-queue wait 123 -c demo --timeout 3
```

exit: 0, 0, 124

```text
Lane 'default' paused for client 'demo'.
WARNING cw.reconcile.roster_snapshot roster_unavailable: cause=failed: ... '['claude', 'agents', '--json']' returned non-zero exit status 97.; treating as a daemon outage
WAITING | #123 | pending: lane_paused (last_tick, 1s ago) | lane default is paused (operator); resume it explicitly
Timeout waiting for 123 (>3s)
```

The ticket stayed pending. The stub alone also holds the tick back, so this does not prove
that the pause is what stopped the claim. The documented `spawned=1` line was not seen.

### E10: connected dispatcher entries

run 2026-12-25, cw v1.136.0

```sh
python3 -c "import json; print(sorted(json.load(open('.mcp.json'))['mcpServers']))"
cw operator-channel proxy --help
cw queue-channel proxy --help
cw pr-channel proxy --help
```

exit: 0 (each command)

```text
['cw-operator', 'cw-pr-events', 'cw-queue-events']
  Start the MCP stdio proxy for cw-operator (add to .mcp.json).
  Start the MCP stdio proxy for cw-queue-events (add to .mcp.json).
  Start the MCP stdio proxy for cw-pr-events (add to .mcp.json).
```

The file is the JSON block from the recipe, unchanged.

### E11: mixed clients

run 2026-12-25, cw v1.136.0

```sh
cw config stops -c demo
cw config stops -c mature
cw dev-queue add 123 -c demo
cw dev-queue add 77 -c mature
```

exit: 0 (each command)

```text
demo
  lane default
    before implementation: manual (lane)
    before review: manual (lane)
    before finalize: finalize_gate=manual (lane), signoff=none (default)
mature
  lane default
    before implementation: none (default)
    before review: none (default)
    before finalize: finalize_gate=none (default), signoff=none (default)
Enqueued 123 -> demo (priority=0)
Enqueued 77 -> mature (priority=0)
```

`clients.yaml` is the recipe's block with the two paths replaced.

### E12: return one client to guided work

run 2026-12-25, cw v1.136.0
stubbed: gh

```sh
cw dev-queue cancel 123 -c demo
cw guided status 123 -c demo
cw dev-queue tasks -c mature
```

exit: 0 (each command)

```text
Cancelled 123 in demo dev-queue.
  "next": "intake"
77            mature            pending
```

### E13: the v1.132.1 fixture

run 2026-12-25, cw v1.132.1

```sh
cw init r-false --path $RH/repos/up/r-false --branch main
cw dev-queue add 101 -c r-false
cw dev-queue add 102 -c r-false --lane slow --priority 5 --signoff operator --hold-finalize
cw dev-queue add 103 -c r-true
cw dev-queue add 104 -c r-true
cw dev-queue cancel 104 -c r-true
cw lane pause r-true default
```

exit: 0 (each command)

```text
  ~/.claude/settings.json — Bash(cw:*) allow entry added
schema_version 68
ticket_id=101 client=r-false status=pending priority=0 lane=default stage=plan signoff=None hold_finalize=None
ticket_id=102 client=r-false status=pending priority=5 lane=slow stage=plan signoff=operator hold_finalize=manual
ticket_id=103 client=r-true status=pending priority=0 lane=default stage=plan signoff=None hold_finalize=None
ticket_id=104 client=r-true status=cancelled priority=0 lane=default stage=plan signoff=None hold_finalize=None
```

The rows are read from `dev_queue.json`. Five repositories set `pr.auto_merge` to `true`,
to `false`, not at all, with no file, and to `false` on the base branch only.

### E14: upgrade to the candidate

run 2026-12-25, cw v1.136.0

```sh
uv tool install --force "claude-workspace[mcp] @ git+https://github.com/mattwwarren/claude-workspace.git@${CW_TAG}"
cw --version
cw skills install
```

exit: 0, 0, 1

```text
Installed 1 executable: cw
cw, version 1.136.0
cw 1.136.0 -> $RH/homes/up/.claude: 21 written, 77 unchanged, 0 pruned, 2 refused
refused commands/post-review.md: edited since cw wrote it
refused commands/setup.md: edited since cw wrote it
Re-run with --force to overwrite; each current copy is backed up first.
```

`cw doctor` then warns about those two files and ends `Run: cw skills install`, which is
the command that refused them (#4564).

### E15: what the upgrade changed

run 2026-12-25, cw v1.136.0

```sh
diff pre-upgrade/user-files.txt post-upgrade/user-files.txt
diff pre-upgrade/state-files.txt post-upgrade/state-files.txt
diff pre-upgrade/raw-rows.txt post-upgrade/raw-rows.txt
diff pre-upgrade/lanes.txt post-upgrade/lanes.txt
cw dev-queue add 105 -c r-true
diff pre-upgrade/user-files.txt post-write/user-files.txt
diff pre-upgrade/raw-rows.txt post-write/raw-rows.txt
```

exit: 0, 0, 0, 0, 0, 0, 1

```text
Enqueued 105 -> r-true (priority=0)
5a6
> ticket_id=105 client=r-true status=pending priority=0 lane=default stage=plan signoff=None hold_finalize=None
```

`user-files.txt` holds a sha256 for `clients.yaml`, `orchestrator.yaml`,
`~/.claude/settings.json`, the user's own command, both hand-edited commands and every file
in the five repositories, including `.git/hooks`, `.mcp.json` and both settings files.

### E16: merge decisions before and after

run 2026-12-25, cw v1.136.0
stubbed: gh

```sh
prep_pr_finalize.py check-automerge-allowed --repo-path <repo>
prep_pr_finalize.py check-merge-allowed --repo-path <repo> --no-pr
```

exit: 0 for true, 1 for false

```text
check-automerge-allowed     v1.132.1   v1.136.0   v1.133.0   v1.132.1 again
r-true (true)               true       true       true       true
r-false (false)             false      false      false      false
r-nokey (file, no key)      true       true       true       true
r-nofile (no file)          true       true       true       true
r-basefalse (base only)     true       false      false      true
```

This table is assembled from four probe runs: before and after the upgrade, then in E20 and
E21. `check-merge-allowed` does not exist in
v1.132.1. On v1.136.0 it answered `true`, `false`, `true` and `true` for the first four, and
`false` for the last when given a pull request number.

### E17: the v1.0.0 fixture

run 2026-12-25, cw v1.0.0

```sh
./scripts/install.sh
./scripts/install-skills.sh
cw init legacy --path $RH/repos/v100/legacy --purposes impl,debt
cw dev-queue add 201 -c legacy
```

exit: 0 (each command)

```text
cw, version 1.0.0
    auto_purposes:
    - impl
    - debt
sessions.json schema_version 7
dev_queue.json schema_version 2
  ticket_id=201 client=legacy status=pending priority=0 lane=<absent> stage=<absent>
```

`install.sh` at v1.0.0 runs `uv tool install --from <path> --force claude-workspace`, and
uv 0.14.0 accepted it. With the `[mcp]` extra, uv refuses (E26). `docs/INSTALL.md` said
that uv had removed the flag, and is corrected. A comment in `scripts/install.sh` still
says it. Session rows were written
with v1.0.0's own models.

### E18: upgrade from v1.0.0

run 2026-12-25, cw v1.136.0

```sh
uv tool install --force "claude-workspace[mcp] @ git+https://github.com/mattwwarren/claude-workspace.git@${CW_TAG}"
cw skills install
cw config show
sha256sum -c user.sha
cw skills install --force
```

exit: 0, 1, 0, 0, 0

```text
refused commands/auto-dev.md: not installed by cw
refused commands/prep-pr.md: not installed by cw
cw 1.136.0 -> $RH/homes/up100/.claude: 0 written, 90 unchanged, 0 pruned, 10 refused
WARNING cw.models.client client legacy: ignoring retired setting auto_purposes -- the cw start session surface was removed (RFC 0013); delete it from clients.yaml
$RH/homes/up100/.config/cw/clients.yaml: OK
$RH/homes/up100/.claude/settings.json: OK
cw 1.136.0 -> $RH/homes/up100/.claude: 10 written, 90 unchanged, 0 pruned, 0 refused
```

The summary line with ten refusals is from a repeat run; the first run wrote 90 files. The
retired key loads and the file is not rewritten. Four v1.0.0 commands that cw no longer
installs stay even after `--force` (#4564).

### E19: migrate the v1.0.0 state

run 2026-12-25, cw v1.136.0
stubbed: claude, gh

```sh
cw dev-queue run --once -c legacy --max-parallel 1 --no-auto-ff
cw migrate-sessions
cw migrate-sessions --confirm <digest>
cw dev-queue add 202 -c legacy
ls -A ~/.local/share/cw
```

exit: 0 (each command)

```text
WARNING cw._config_migrate State v22 dropped 1 legacy USER sessions
{"session_ids": ["112e3f5e"], "count": 1, "digest": "13b0a57f..."}
Retired 1 sessions. Backup and audit saved.
sessions.json schema_version 23
  name=legacy/daemon client=legacy purpose=impl status=completed completed_reason=user
dev_queue.json schema_version 68
  ticket_id=201 client=legacy status=pending priority=0 lane=default stage=plan
  ticket_id=202 client=legacy status=pending priority=0 lane=default stage=plan
.sessions.json.0.x-backup
.sessions.json.v22-13b0a57f....backup
```

The tick, on a paused lane, left `sessions.json` at schema 7 until the confirmation. The
procedure is in the dispatch runbook, and the "Upgrading" section does not link it (#4565).

### E20: roll back to v1.133.0

run 2026-12-25, cw v1.133.0
stubbed: gh

The upgrade did not write the four keys that E20 and E21 see rejected. After the upgrade and
before the first run's step 2 backup, the rehearsal added them by hand, with a helper
script, to client `r-false` in the fixture's `clients.yaml`: `finalize_gate: manual`,
`impl_gate: manual`, `review_gate: manual` and `worktree_setup` with the one entry
`["true"]`. That run's log does not show the command that added them or any output from it,
so neither was recorded. The values match the rejections in that log.

```sh
# reset the home to the first run's step 2 backup, then return to the candidate
cp -a $RH/backup/up/cw/. $RH/homes/up/.local/share/cw/
cp -a $RH/backup/up/clients.yaml $RH/homes/up/.config/cw/clients.yaml
export CW_TAG=v1.136.0
uv tool install --force "claude-workspace[mcp] @ git+https://github.com/mattwwarren/claude-workspace.git@${CW_TAG}"
cw skills install
# steps 1 and 2
cw dev-queue tasks --status running
mkdir -p $RH/backup/up-r2
cp -a $RH/homes/up/.local/share/cw $RH/backup/up-r2/cw
cp -a $RH/homes/up/.config/cw/clients.yaml $RH/backup/up-r2/clients.yaml
# step 4, then step 3 after the rejection is seen
export CW_TAG=v1.133.0
uv tool install --force "claude-workspace[mcp] @ git+https://github.com/mattwwarren/claude-workspace.git@${CW_TAG}"
cw config show
python3 $RH/drop_keys.py $RH/homes/up/.config/cw/clients.yaml finalize_gate
cw config show >/dev/null
cw config stops -c r-false
cw skills install
# repeat the snapshot, including both merge probes, and compare
diff pre-upgrade/raw-rows.txt r2-133/raw-rows.txt
diff pre-upgrade/probes.txt r2-133/probes.txt
diff pre-upgrade/user-files.txt r2-133/user-files.txt
```

exit: 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 1, 1, 1, 1

```text
cw 1.136.0 -> $RH/homes/up/.claude: 21 written, 77 unchanged, 0 pruned, 2 refused
No tasks found.
Error: $RH/homes/up/.config/cw/clients.yaml: invalid config for client 'r-false': 1 validation error for ClientConfig
finalize_gate
  Extra inputs are not permitted
removed:     finalize_gate: manual
  lane slow
    before finalize: finalize_gate=manual (lane), signoff=operator (lane)
refused commands/post-review.md: edited since cw wrote it
refused commands/setup.md: edited since cw wrote it
pruned skills/guided-issue
cw 1.133.0 -> $RH/homes/up/.claude: 12 written, 85 unchanged, 1 pruned, 2 refused
> ticket_id=105 client=r-true status=pending priority=0 lane=default stage=plan signoff=None hold_finalize=None
< r-true merge: exit=2
> r-true merge: true exit=0
< r-false merge: exit=2
> r-false merge: false exit=1
< r-basefalse automerge: true exit=0
< r-basefalse merge(pr): exit=2
> r-basefalse automerge: false exit=1
> r-basefalse merge(pr): false exit=1
< 7ebfe953b6bebec0d475be25d9749ceddd260a1c072dd49c78f5506c22cdd311  homes/up/.config/cw/clients.yaml
> 1c4f78334ec82f761faad844c4887a21c20d7820f7c73018850feb376224b943  homes/up/.config/cw/clients.yaml
```

The exit 1 from each `cw skills install` is the documented refusal. `pre-upgrade` was taken
on v1.132.1, which has no `check-merge-allowed`, so those probes now answer. The
`clients.yaml` difference is expected: the three keys that v1.133.0 knows are still there.
`drop_keys.py` removes the named client-level keys and their nested lines.

### E21: roll back to v1.132.1

run 2026-12-25, cw v1.132.1
stubbed: gh

```sh
export CW_TAG=v1.132.1
uv tool install --force "claude-workspace[mcp] @ git+https://github.com/mattwwarren/claude-workspace.git@${CW_TAG}"
cw config show
python3 $RH/drop_keys.py $RH/homes/up/.config/cw/clients.yaml worktree_setup review_gate impl_gate
cw config show >/dev/null
cw skills install
diff pre-upgrade/user-files.txt r2-132/user-files.txt
diff pre-upgrade/commands.txt r2-132/commands.txt
diff pre-upgrade/probes.txt r2-132/probes.txt
diff pre-upgrade/raw-rows.txt r2-132/raw-rows.txt
diff pre-upgrade/lanes.txt r2-132/lanes.txt
diff pre-upgrade/state-files.txt r2-132/state-files.txt
diff post-write/state-files.txt r2-132/state-files.txt
```

exit: 0, 0, 1, 0, 0, 1, 0, 0, 0, 1, 1, 1, 1

```text
Error: $RH/homes/up/.config/cw/clients.yaml: invalid config for client 'r-false': 3 validation errors for ClientConfig
worktree_setup
review_gate
impl_gate
cw 1.132.1 -> $RH/homes/up/.claude: 14 written, 82 unchanged, 1 pruned, 2 refused
> ticket_id=105 client=r-true status=pending priority=0 lane=default stage=plan signoff=None hold_finalize=None
<   paused since 2026-12-25T12:46:14Z (0m ago) by operator
>   paused since 2026-12-25T12:46:14Z (37m ago) by operator
4c4
< a6c994600fe8d034721b4e659a412cf69d06b30fa98a599ba8f322a2447c530d  homes/up/.local/share/cw/dev_queue.json
---
> 19af8e8e7ba9a11be6114534d8e42021ba196fbbb73b502b3547a7bfe102f918  homes/up/.local/share/cw/dev_queue.json
8a9,10
> a6c994600fe8d034721b4e659a412cf69d06b30fa98a599ba8f322a2447c530d  homes/up/.local/share/cw/dev_queue.json.bak-1798202783577606390
> 19af8e8e7ba9a11be6114534d8e42021ba196fbbb73b502b3547a7bfe102f918  homes/up/.local/share/cw/dev_queue.json.bak-1798202917563353240
10c12
< 54aaa27bd9740b2bc2deb1e7007b8d8c05fa26822ed5fb6f235a481c102cc3a0  homes/up/.local/share/cw/events/inbox.jsonl
---
> 827d9a59c4a0be6ce0ab12a298e78f2dba149350ef01765f5af00858e9fd6c1f  homes/up/.local/share/cw/events/inbox.jsonl
9a10
> 19af8e8e7ba9a11be6114534d8e42021ba196fbbb73b502b3547a7bfe102f918  homes/up/.local/share/cw/dev_queue.json.bak-1798202917563353240
```

The two refusals are again the hand-edited commands. `post-write` is the snapshot taken after
ticket 105 was added on v1.136.0. Against it, the only difference in the state files is one
more queue backup. That file is not in the step 2 backup: it was left by the first run, and
copying a backup over a directory does not delete files.

### E22: roll back to v1.0.0

run 2026-12-25, cw v1.0.0

```sh
cw --version
cw skills install
cw dev-queue add 203 -c legacy
```

exit: 0, 2, 0

```text
cw, version 1.0.0
Error: No such command 'skills'.
Enqueued 203 -> legacy (priority=0)
sessions.json schema_version 23
dev_queue.json schema_version 2
  ticket_id=201 client=legacy status=pending priority=0 lane=<absent> stage=<absent>
  ticket_id=202 client=legacy status=pending priority=0 lane=<absent> stage=<absent>
```

The queue was at schema 68 with lanes and stages before this write. The backup from step 2
was not restored in this run.

### E23: the printed fix for cw-deps-drift

run 2026-12-25, cw v1.136.0
stubbed: claude (only doctor's version check, not shown)

```sh
cw doctor | grep cw-deps-drift
uv tool install --reinstall -e '$RH/src/clone[mcp]'
cw doctor | grep cw-deps-drift
```

exit: 0 (each command)

```text
  [WARN] cw-deps-drift — mcp 2.4.1 installed != 2.1.1 locked (extra mcp); starlette 1.11.2 installed != 1.1.0 locked (extra mcp); uvicorn 0.58.0 installed != 0.48.0 locked (extra mcp) — ...
  [WARN] cw-deps-drift — mcp 2.4.1 installed != 2.1.1 locked (extra mcp); starlette 1.11.2 installed != 1.1.0 locked (extra mcp); uvicorn 0.58.0 installed != 0.48.0 locked (extra mcp) — ...
```

The drift came from the documented clone install (E4) and was not forced. The workaround in
#4368, a constraints file exported from the lock, cleared it: `3 optional-extra package(s)
match uv.lock`. It is not in the published docs. It ran from the clone:

```sh
uv export --quiet --frozen --extra mcp --no-dev --no-emit-project --no-hashes -o $RH/tmp/constraints.txt
uv tool install --reinstall -c $RH/tmp/constraints.txt --editable '$RH/src/clone[mcp]' 2>&1 | tail -1
cw doctor | grep cw-deps-drift
git status --short
```

exit: 0 (each command)

```text
Installed 1 executable: cw
  [OK] cw-deps-drift — 3 optional-extra package(s) match uv.lock
```

### E24: the freeze check's printed fix does nothing

run 2026-12-25, cw v1.136.0

```sh
python3 .claude/scripts/check_changelog_frozen.py --merge-into origin/main
cw worktree changelog-sync --base main
```

exit: 1, then 0

```text
  [merge_changes_released_section] v1.135.0: changed
check_changelog_frozen: fix: run `cw worktree changelog-sync --base main` from the PR's worktree, push, and let CI re-run; never edit a released section by hand
  "state": "clean",
  "inserted": [],
```

The branch forked at v1.134.0, where `[Unreleased]` was empty. The result was the same with
one release cut (v1.135.0) and with two (v1.136.0). An ordinary merge of `origin/main`
fixed it (#4563).

### E25: changelog-sync across two releases

run 2026-12-25, cw v1.136.0

```sh
cw worktree changelog-sync --base main
python3 .claude/scripts/check_changelog_frozen.py --merge-into origin/main
```

exit: 0, 0

```text
  "state": "moved",
  "inserted": [
    "- A4 rehearsal entry (#9998)."
hook ran: exit 0, MERGE_HEAD=d2ffed18133432936fd59edeb070d2c3b08129a8
check_changelog_frozen: OK — merging HEAD into origin/main leaves every released CHANGELOG section unchanged
```

This branch forked just before v1.135.0 with entries already under `[Unreleased]`, and
`origin/main` was at v1.136.0. The failure in #4070 did not appear. The hook was a
hand-written script that runs the repository's freeze check. The real `pre-commit`
framework was not installed, and the hook line is from a repeat run with logging added, so
this does not show that #4070 is fixed.

### E26: uv refuses `--from` with the mcp extra

run 2026-12-25, cw v1.136.0

```sh
uv tool install --from $RH/src/clone --force 'claude-workspace[mcp]'
git -C $RH/src/clone describe --tags
uv --version
```

exit: 2, 0, 0

```text
error: Package requirement (`$RH/src/clone`) provided with `--from` conflicts with install request (`claude-workspace[mcp]`)
v1.136.0
uv 0.14.0 (x86_64-unknown-linux-gnu)
```

## Unresolved blockers

These keep the recommendation at no-go:

- **#4449 (A5):** open, with no conformance report on the candidate.
- **#4421 (B4):** every live exit and delivery cell is `untested`.
- **#4422 (A2):** the per-step results of the guided rehearsal are not recorded, and the
  merge and a resumed run have not been shown.

Defects filed from this run:

- **#4563:** `changelog-sync` reports `clean` on a branch that the freeze check rejects.
- **#4564:** an upgrade from v1.0.0 leaves old cw commands, and doctor repeats the refused
  command.
- **#4565:** "Upgrading" omits `cw migrate-sessions`, and rollback step 4 fails below
  v1.122.0.
- **#4566:** doctor fails on a fresh install without Codex.
- **#4567:** `cw guided status` needs `origin/HEAD`.

Already open:

- **#4368:** reproduced (E23).
- **#4070:** not reproduced, with the limit given in E25.
- **#4385:** the check detects the state (E24). The automatic repair was not run.
- **#2924 and #4031:** not exercised.

## Steps owed on the isolated host

Set up the host as in the
[B4 rehearsal checklist](rfc-0026-b4-operator-delivery-2026-12.md#rehearsal-checklist):
a dedicated OS user, container or VM with its own harness logins, and a disposable GitHub
repository.

1. **one-issue-live:** follow the
   [A2 steps](rfc-0026-a2-guided-rehearsal-2026-12.md#steps), including the merge and a
   resumed run. Run both `gh api` checks from the recipe. Record on #4422.
2. **queue-live-tick:** run `cw dev-queue run --once -c demo --max-parallel 1` with the
   real `claude`. Confirm the `spawned=1` line, then follow the ticket with
   `cw dev-queue wait 123 -c demo --timeout 30`.
3. **connected-live-delivery:** run the B4 cells per harness. Record on #4421.
4. **mixed-live-dispatch:** with the recipe's `clients.yaml`, run ticks until `demo` stops
   before implementation while `mature` continues. Release it with
   `cw dev-queue approve 123 -c demo`.
5. **return-to-guided-live:** cancel `demo`'s ticket, then run `/guided-issue 123` while
   `mature` still has work queued. Confirm that no tick starts a worker for `demo`.
6. **shipped-pr-freeze-repair:** ship a pull request with a CHANGELOG entry, cut a release
   under it, and record what a tick does.
7. **relax-the-stops (not run, no matrix cell):** after a complete guided run, from the
   ticket's worktree, run `cw guided offer 123 -c demo`, then
   `cw guided preview 123 -c demo --keep` and confirm that `clients.yaml` is unchanged. Run
   `cw guided preview 123 -c demo --all`. A person then runs the printed
   `cw guided apply` command, and `cw guided undo 123 -c demo`.

## Acceptance

| Acceptance item | Status | Met by the worker run | Open |
|---|---|---|---|
| Run the documented paths on isolated clients; record results, combinations and blockers | partly met | Install, configuration and queue commands in throwaway homes | Every live harness cell |
| Upgrade a 1.x fixture; verify preservation and rollback | partly met | v1.132.1 upgrade and rollback, with permissions, hooks, pending rows and merge settings | Running and parked tickets; the v1.0.0 path has #4564 and #4565 |
| Demonstrate mixed clients and a return to guided work; publish a recommendation | partly met | Effective stops, queue rows and guided status; this recommendation | Dispatch with a held stop, and a guided session after it |

## Recommendation

**NO-GO.** The evidence is incomplete. No acceptance item is fully met, and six of the
twenty cells were not run.

- **What the worker run supports:** a fresh install works, a customized v1.132.1 setup keeps
  its settings and pending work through the upgrade, and the documented rollback to v1.133.0
  and v1.132.1 works.
- **What is missing:** the live cells above, the A5 verdict (#4449), the B4 live results
  (#4421) and the A2 per-step results (#4422).
- **What would change it:** the isolated-host steps recorded as `worked`, a favourable A5
  verdict, and a decision on each defect above: fix it before the release, or accept it as a
  known limit. The rows that are `attempted_failed` need a new run after a fix.

This document cuts no release and changes no version.
