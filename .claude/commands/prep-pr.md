---
description: "Full PR prep: commit, self-review, fix loop, scope check, ship"
argument-hint: "[--max-cycles N] [--skip-review] [--base <branch>] [--headless]"
allowed-tools: ["Bash", "Glob", "Grep", "Read", "Task", "Skill", "AskUserQuestion"]
---

# Prep PR

Full PR preparation orchestrator: commit → self-review → fix → quality gates → ship. Monitors scope creep and surfaces conflicts to the user at each step.

**Arguments:** "$ARGUMENTS"

---

<!-- el: prep-pr.headless-mode -->
## Headless Mode

`/prep-pr` is delegated to by the headless `/auto-dev` finalize stage
(`auto-dev-finalize.md` Step 4c → `/prep-pr --headless`). In headless mode there
is no TTY: **every interactive gate that would call `AskUserQuestion` is
forbidden.** Each gate below carries an explicit `**Headless:**` override — read
it in place of the interactive prompt.

<!-- el-begin: prep-pr.universal-rule -->
<!-- el: prep-pr.universal-rule -->
**The universal rule:** a gate collapses to one of

- a **deterministic auto-action** (auto-commit, continue-with-known-state), or
- a **`HEADLESS BLOCK`** when the gate cannot be resolved by the worker itself (the park is addressed to the orchestrator).

Never silently skip a step. A silently-skipped ship step is the exact defect
this mode exists to prevent (feed post / review-monitor registration dropped
with auto-merge still armed). When a gate cannot be auto-resolved, STOP and emit
a `HEADLESS BLOCK` as the **final output**, then halt — do not proceed to any
later step.

**`HEADLESS BLOCK` format** (greppable; the calling agent surfaces it as a
friction **BLOCK**, which the pipeline maps to `blocker.reason: "agent_block"`
per `claude-workspace/docs/headless-contract.md` §2 gate-collapse table, row
"Any other agent BLOCK (Plan / prep-pr / etc.)"):

```
<<<PREP_PR_BLOCK
reason: agent_block
gate: <step + gate name, e.g. "Step 7 quality gate">
details: <verbatim cause — failing gate output, conflicting files, or "no project /ship-it">
PREP_PR_BLOCK>>>
```

`reason:` has one other value: `gate_not_run`, for a gate or push that ran as a gate job and was not run (Steps 1, 7 and 8). Every other block uses `agent_block`.

Do NOT fall back to shipping-anyway, reverting work, or inventing a PR yourself
to route around a block. Emitting the block and halting IS the correct headless
behavior — the orchestrator reads the block and resolves it (escalating to the human only for a genuine product/scope fork).

---

<!-- el-end: prep-pr.universal-rule -->
<!-- el: prep-pr.validate-preconditions -->
## Step 0: Validate Preconditions

Check that we're ready to prepare a PR:

1. **Not on main/master:**
   ```bash
   git branch --show-current
   ```
   If on `main` or `master`, abort with: "Cannot prep a PR from the main branch. Create a feature branch first."

2. **Parse arguments:**
   - `--base <branch>` → base branch for diff comparison (default: the repository default branch, the name `git symbolic-ref --short refs/remotes/origin/HEAD` prints with its leading `origin/` removed; when that is empty too, BLOCK with "pass --base")
   - `--max-cycles N` → maximum review-fix cycles (default: 3). Clean-mode precedence (#2787): the explicit `--max-cycles` flag if given, otherwise `cw review converge config`'s clean-mode `max_cycles`, otherwise 3. Resolve it once here and pass the resolved value to `snapshot` in Step 3.
   - `--skip-review` → skip self-review, jump straight to quality gates
   - `--headless` → non-interactive mode. See **Headless Mode** below. Every
     gate that would otherwise call `AskUserQuestion` collapses to a
     deterministic action or a `HEADLESS BLOCK`. Never prompt.

3. **Has work to ship:**
   ```bash
   git log --oneline <base>..HEAD
   git status --short
   ```
   If no commits and no uncommitted changes, abort: "Nothing to ship. Make some changes first."

4. **Uncommitted changes:** If any exist, ask the user:
   > "There are uncommitted changes. Commit them now before starting PR prep?"
   - **Yes** → Stage and commit (selective staging, descriptive message, never amend)
   - **No** → Abort: "Commit or stash changes before running /prep-pr"

   **Headless:** AUTO-COMMIT (selective staging, descriptive message, never
   amend) and continue. Committing pending work is non-destructive and matches
   Step 8.1; do not abort on this.

<!-- el-begin: prep-pr.sync-with-base-branch -->
<!-- el: prep-pr.sync-with-base-branch -->
## Step 1: Sync with Base Branch

Fetch the base branch, then ask whether merging it would conflict. A branch that is merely behind `<base>`, or whose merge would be clean, is NOT merged: GitHub merges a clean branch itself, and a clean merge never causes a review (the default-branch merge policy, `docs/dispatch-runbook.md` "Default-branch merge policy (#2979)"). Merge only on a conflict, at most once:

```bash
git fetch origin <base>
# Remember whether the fetch worked: the probe reads origin/<base> and never
# fetches, so a stale one must never reach a merge decision.
FETCH_RC=$?
if [ "$FETCH_RC" -eq 0 ]; then
  PROBE_JSON="$(cw worktree merge-probe --base <base>)"
  PROBE_RC=$?
  PROBE_STATE="$(printf '%s' "$PROBE_JSON" | jq -r .state 2>/dev/null)"
  echo "PROBE_RC=$PROBE_RC PROBE_STATE=$PROBE_STATE"
  printf '%s\n' "$PROBE_JSON"
else
  echo "PROBE_RC=skipped PROBE_STATE=skipped"
  echo "git fetch origin <base> failed (exit $FETCH_RC): probe skipped, no merge"
fi
```

The fetch comes first, in the same fence: the probe never fetches, and a stale `origin/<base>` makes it wrongly report `up_to_date` or `clean`. If the fetch fails, do NOT probe: the fence enforces this itself and prints `PROBE_RC=skipped PROBE_STATE=skipped`; log `merge_probe_unavailable` in `friction_highlights` and proceed to Step 2 with no merge. Shell variables do not survive between Bash calls, so read `PROBE_RC` / `PROBE_STATE` from the printed `PROBE_RC=… PROBE_STATE=…` line of that tool result and branch on it below.

- **Exit 0** (`up_to_date` or `clean`) → nothing to do; proceed to Step 2.
- **Exit 3** (`unavailable`, the probe could not tell), or **any other combination** (exit 1 without a `conflict` state, exit 2, an empty or unparseable state: a `cw` crash also exits 1, and a probe that never ran is not a conflict) → log `merge_probe_unavailable` in `friction_highlights` and proceed to Step 2 with no merge. /prep-pr has no later backstop for a conflict (finalize's Step 4c.5 does), so the PR's mergeability state is the remaining check.
- **`PROBE_RC` 1 AND `PROBE_STATE` `conflict`** (both, never the exit code alone) → merge once:
  ```bash
  git merge origin/<base>
  ```
  then follow the two branches below.

- **If merge succeeds cleanly** → push as a gate job and verify. Resolve the runner in its own call:
  ```bash
  GATE_JOB=""
  for candidate in .claude/scripts/gate_job.py scripts/gate_job.py "$HOME/.claude/scripts/gate_job.py"; do
    if [ -r "$candidate" ]; then GATE_JOB="$candidate"; break; fi
  done
  if [ -n "$GATE_JOB" ] && ! python3 "$GATE_JOB" --help >/dev/null 2>&1; then GATE_JOB=""; fi
  echo "GATE_JOB=$GATE_JOB"
  ```
  Shell variables do not survive between Bash calls, so substitute the printed absolute path literally for `<GATE_JOB>` below. Start the push:
  ```bash
  BRANCH=$(git branch --show-current)
  python3 <GATE_JOB> run --name push --command "git push origin HEAD:refs/heads/$(printf '%q' "$BRANCH")"
  ```
  Give that call, and every poll it asks for, a Bash tool `timeout` of at least 200000 and no shell `timeout` wrapper, and read every marker line by Worker Execution Discipline rule 8 in `.claude/commands/auto-dev.md` (exit 75 is not a failed push). The `CW_GATE_JOB_DONE` line is the only verdict; at this push site its `exit=`, or a `CW_GATE_JOB_STALE` line's, is the push's exit status. On exit 0, verify:
  ```bash
  BRANCH=$(git branch --show-current)
  git fetch origin "$BRANCH"
  test "$(git rev-parse origin/"$BRANCH")" = "$(git rev-parse HEAD)"
  ```
  Before any new push start (after a LOST, COLLECTED or STALE line or an errored call), and on `CW_GATE_JOB_NOT_RUN`, run that same fetch-and-compare first: equal means the push landed, so proceed to Step 2 with no second push. **Not run:** `CW_GATE_JOB_NOT_RUN`, or three errored calls in a row, with `origin/<branch>` still behind: headless, emit a `HEADLESS BLOCK` with `reason: gate_not_run`, `gate: "Step 1 sync-with-base push"` and `details:` the marker line, and do NOT proceed to Step 2; interactive, tell the user the push was not run and stop.

  Only when the resolver printed an empty `GATE_JOB=`, or the start call printed `CW_GATE_JOB_ERROR ... job=none` with no earlier line naming a job, push plainly instead (tool `timeout` 600000, and add `gate_job_unavailable: <cause>` to the friction report):
  ```bash
  BRANCH=$(git branch --show-current)
  git push origin HEAD:refs/heads/"$BRANCH"
  git fetch origin "$BRANCH"
  test "$(git rev-parse origin/"$BRANCH")" = "$(git rev-parse HEAD)"
  ```
  - **On success** → proceed to Step 2.
  - **On push failure or verify mismatch**: ask the user:
    > "Failed to push the merged branch to origin (<error>). Retry the push, or abort /prep-pr?"
    - **Retry** → re-attempt the push once.
    - **Abort** → stop /prep-pr.

    **Headless:** emit `HEADLESS BLOCK` (`gate: "Step 1 sync-with-base push"`, `reason: agent_block` per this file's fixed convention, `details:` the verbatim push failure output). Do NOT retry automatically in headless mode and do NOT proceed to Step 2 — an unavailability condition (auth/network) needs the orchestrator to resolve and requeue, not a blind retry.
- **If merge conflicts** → surface the conflicting files to the user:
  > "Merge conflicts with `<base>`. Conflicting files: [list]. Resolve before continuing?"
  - **Yes** → help resolve conflicts, commit the merge. When resolving a CHANGELOG conflict, never edit or remove a released `## [X.Y.Z]` section; your entry goes under `[Unreleased]`.
  - **Abort** → `git merge --abort`, stop /prep-pr

  **Headless:** run `git merge --abort` to restore a clean tree, then emit a
  `HEADLESS BLOCK` (`gate: "Step 1 sync-with-base"`, `details:` the conflicting
  file list). Do NOT attempt an autonomous conflict resolution — a mis-resolved
  merge is worse than a surfaced block.

<!-- el-end: prep-pr.sync-with-base-branch -->
<!-- el-begin: prep-pr.detect-quality-gates -->
<!-- el: prep-pr.detect-quality-gates -->
## Step 2: Detect Quality Gates

Resolve the backing script before anything else. The checked-out repo's copy is the source of truth: the installed `~/.claude/scripts/...` path is current only when claude-workspace's `scripts/install-skills.sh` has linked it there, and a stale copy from any other checkout silently lacks subcommands this file calls; the fence below treats a copy without the `gate-timeout` subcommand as stale. Probe the repo layouts first and the installed path last, and STOP on a stale hit rather than improvising:

```bash
PREP_PR_STATE=""
for candidate in .claude/scripts/prep_pr_state.py scripts/prep_pr_state.py "$HOME/.claude/scripts/prep_pr_state.py"; do
  if [ -f "$candidate" ]; then PREP_PR_STATE="$candidate"; break; fi
done
if [ -z "$PREP_PR_STATE" ]; then
  echo "prep_pr_state.py not found (probed .claude/scripts/, scripts/, ~/.claude/scripts/)"; exit 1
fi
if ! grep -q 'gate-timeout' "$PREP_PR_STATE"; then
  echo "STALE: $PREP_PR_STATE predates #1432 (no gate-timeout subcommand) — reinstall it or use the repo copy"; exit 1
fi
echo "PREP_PR_STATE=$PREP_PR_STATE"
```

Shell state does not persist between `Bash` tool calls: every later `"$PREP_PR_STATE"` invocation in this file means the path printed here — substitute it literally, or re-run the resolver at the top of the same call. Never fall back to a bare `~/.claude/scripts/prep_pr_state.py`; if the resolver reports STALE, surface that verbatim (headless: `HEADLESS BLOCK`, `gate: "Step 2 script resolution"`) instead of improvising the gates yourself.

Run the resolved script to auto-detect quality gates:

```bash
"$PREP_PR_STATE" detect-gates
```

This scans for `pyproject.toml`, `package.json`, `Cargo.toml`, `go.mod` and checks the project's `CLAUDE.md` for `## Quality Gates` overrides. `CLAUDE.md` remains the canonical contract filename even when this workflow is reused from Codex.

- **`package.json` gates come from the declared `scripts`.** `scripts.lint` gives `npm run lint` (autofix `npm run lint -- --fix`), `scripts.test` gives `npm test`, and `scripts.typecheck` gives `npm run typecheck`. Without a typecheck script, `npx tsc --noEmit` runs only when a root `tsconfig.json` exists. A repo with neither gets no such gate, and `detected_from` still lists `package.json`. The npm-init placeholder test script is not a test gate. These scripts are read from the branch's own `package.json` in the worktree, unlike CLAUDE.md gate policy, which comes from the default branch.

How the `## Quality Gates` section is read:

- **Source: the default branch's committed `CLAUDE.md`.** With no `--claude-md` path, `detect-gates` reads `./CLAUDE.md` as committed on the remote default branch (whatever `origin/HEAD` points at), so a branch cut before a gate change, or one that edits its own gate list, is still held to the default branch's gates; a branch's own gate edits count once they merge. When there is no git repo, no `origin/HEAD`, or no such file on that branch, it falls back to the worktree's `CLAUDE.md`, as before. The result's `claude_md_source` (`default-branch` or `worktree`) says which copy was used; `detected_from` is unchanged. An explicit `--claude-md` path always wins.
- **A bash code block is authoritative.** When the block yields at least one gate, the ecosystem defaults are dropped entirely (`detected_from` is then just `["CLAUDE.md"]`); the block is the complete gate set. A block with no commands, or an unclosed fence, is ignored and the defaults stay.
- **Bullet gates** use `- name: command [| autofix]`, where `name` is a single token (no spaces). A command may be wrapped in one backtick pair. Other bullets, such as `- No suppressions (...) without explicit approval`, are prose and are not gates. With no bash block, a bullet gate replaces the same-named ecosystem default; alongside a bash block, a block gate replaces a same-named bullet gate.
- **Gate names** are the executable (`mypy`, `pre-commit`, `diff-cover`). Gates that share an executable are named `<tool>-<qualifier>` from the subcommand or `-m` marker, e.g. `ruff-check`, `ruff-format`, `pytest-not-integration`, `pytest-integration`.
- **No automatic autofix for bash-block gates.** The bash block has no autofix syntax, so `/prep-pr` no longer auto-fixes format failures (previously the ecosystem `ruff-format` default supplied `ruff format .`) for repos whose gates come from a `CLAUDE.md` bash block. Autofix is available only for bullet-declared gates whose name is not also a bash-block gate. A failing block gate such as `ruff-format` is fixed directly by the AI, or by the Step 7 fix loop for gates without an autofix.

Store the result — you'll run these gates in Step 7.

## Step 3: Capture Initial Scope Snapshot

```bash
"$PREP_PR_STATE" snapshot --base <base> --max-cycles <N>
```

This records the initial diff metrics (files, additions, deletions, directories) for scope creep detection later.

If `--skip-review` is in arguments → jump to **Step 7**.

<!-- el-end: prep-pr.detect-quality-gates -->
<!-- el: prep-pr.run-self-review -->
## Step 4: Run Self-Review

Invoke the `/review` skill targeting the diff against the base branch:

```
/review <base>
```

Parse the output:
- **"No actionable issues found"** (or equivalent clean result) → proceed to **Step 7** (quality gates)
- **Findings exist** → proceed to **Step 5**

## Step 5: Present Findings, Get User Decision

Summarize the review findings:
- Count of **MUST_FIX** findings
- Count of **SHOULD_FIX** findings
- List each finding: file, line, severity, description

Ask the user:

> "Review found N MUST_FIX and M SHOULD_FIX issues. How to proceed?"

Options:
1. **Fix all issues** — fix both MUST_FIX and SHOULD_FIX
2. **Fix MUST_FIX only** — skip SHOULD_FIX items
3. **Skip fixes** → jump to quality gates
4. **Abort** — stop /prep-pr entirely

**Headless:** AUTO — fix all MUST_FIX findings via Step 6; note SHOULD_FIX
findings (do not fix, do not block) and continue. Never abort on review
findings alone. (In the `/auto-dev` pipeline this step is unreachable —
finalize invokes `/prep-pr --skip-review`, having already run scope-aware
review in Stage 3 — so this override only applies to standalone headless use.)

## Step 6: Fix Issues

### Small number of findings (1–3):

Fix directly in the current session. For each finding:
1. Read the file
2. Apply the fix
3. Commit the change

### Large number of findings (4+):

Spawn parallel subagents via the Task tool (`subagent_type: "general-purpose"`), grouped by file for exclusive ownership. Each agent receives:
- The findings for its assigned files
- The project's CLAUDE.md (if present)
- Instruction to fix and commit each change

**After all fixes are applied:**

1. **Capture new scope snapshot:**
   ```bash
   "$PREP_PR_STATE" snapshot --base <base>
   ```

2. **Check for scope creep:**
   ```bash
   "$PREP_PR_STATE" check-scope
   ```

3. **If scope creep is detected** (file count +30%, line count +50%, new non-test files, new directories):

   Surface to the user with specific metrics:
   > "Scope creep detected: file count grew by X%, line count by Y%. New files: [list]. Continue, revert fixes, or abort?"

   Options:
   - **Continue** — proceed with expanded scope
   - **Revert** — `git revert` the fix commits
   - **Abort** — stop entirely

   **Headless:** CONTINUE with the expanded scope and record the creep metrics
   (grown file/line counts, new files) so the caller can echo them into
   `friction_highlights`. Do NOT revert (destructive to just-applied fixes) and
   do NOT abort — the scope grew from resolving this run's own review findings.

4. **Conflict detection:** If a fix introduced new findings that didn't exist before (regressions), flag this to the user:
   > "Fix cycle may have introduced new issues. Review recommended before continuing."

<!-- el: prep-pr.run-quality-gates -->
## Step 7: Run Quality Gates

**Headless only: CI-evidence deferral (#3618).** Interactive Step 7 skips this paragraph and runs every gate. In a headless run, first ask which detected gates the base branch's committed `quality_gates.ci_evidence` maps to CI checks; those gates are not run here, because the PR does not exist yet and CI will run them on it. Resolve the finalize script in the same Bash call as every use of it (shell state does not persist between Bash calls; the probe order mirrors Step 2 and finalize's self-heal fence):

```bash
FINALIZE=""
for candidate in .claude/scripts/prep_pr_finalize.py scripts/prep_pr_finalize.py "$HOME/.claude/scripts/prep_pr_finalize.py"; do
  if [ -f "$candidate" ]; then FINALIZE="$candidate"; break; fi
done
```

Then run `"$PREP_PR_STATE" ci-deferral --base <base>`. If it exits non-zero, is not JSON, or lacks `deferred`, run every gate locally and record friction `ci_evidence_unavailable: ci-deferral <cause>`. If `deferred` is non-empty, require `$FINALIZE` set and `grep -q 'ci-hold' "$FINALIZE"` (a stale copy lacking it is not usable), then run `"$FINALIZE" ci-hold set --base <base> --gates-json '<the deferred array verbatim>'` FIRST. If that fails, or `$FINALIZE` cannot be used, run every gate locally and record `ci_evidence_unavailable: ci-hold set <cause>`. On success, skip each deferred gate, log `create_path_gate_ci_deferred: <gate> via <checks>` (checks joined with `, `), and run the `local` gates through the loop below. Every "run every gate locally" fallback above first makes one best-effort `"$FINALIZE" ci-hold release --repo-path "$(git rev-parse --show-toplevel)"` (only when `$FINALIZE` supports `ci-hold`; ignore its failure, but record `ci_evidence_unavailable: ci-hold release <cause>`), so a hold left by an earlier attempt cannot park a PR whose gates all ran locally. Commits made later in the same run (Step 7 autofix, a fix-loop commit, Step 8 "remaining changes", ship-it's changelog commit) leave the hold `active` by ancestry, so this paragraph adds no second `ci-hold set` before Step 8; a loop back to Step 7 re-runs `ci-deferral` and `ci-hold set` at the new HEAD. If `deferred` is empty and `$FINALIZE` supports `ci-hold`, run `"$FINALIZE" ci-hold set --base <base> --gates-json '[]'` to clear any stale hold for this head. A deferred gate leaves the PR unarmed: ship-it Step 4 sees the hold through `check-automerge-allowed` and leaves the PR open. The PR stays unarmed here; finalize then arms it, waits for the mapped checks, or parks `awaiting_ci_evidence`.

Run each gate detected in Step 2, in order, except the gates deferred above.

For each gate, first check whether it already passed at this exact commit:
```bash
"$PREP_PR_STATE" gate-pass check <gate-name>
```
`<gate-name>` is the name exactly as `detect-gates` printed it; the script looks the gate's command up itself, so do not pass the command. If the JSON has `skip: true`, do not run the gate and do not start its job: treat it as passed, quote the printed `message` (it carries the SHA the skip relied on) in your reply, and go to the next gate; the script has already recorded the skip in `.claude/prep-pr-state.json` and Step 10 reports it. If `skip` is `false` (any `reason`), or the subcommand errors (for example a stale installed script without `gate-pass`), run the gate normally as described below.
Install and sync gates that mutate the environment (for example `uv sync`, `pip install`) are never eligible for a skip; the script reports `reason: "environment-mutating"` for them, so run them normally. A `uv run` gate (for example `uv run mypy`) is not environment-mutating and stamps like any other gate.

**Gate jobs, headless and interactive alike.** Every gate runs as a gate job, which has no time limit: nothing in this step ends a gate on elapsed time, and nothing here is ever backgrounded. Resolve the runner once, in its own call (the probe order matches Step 2):
```bash
GATE_JOB=""
for candidate in .claude/scripts/gate_job.py scripts/gate_job.py "$HOME/.claude/scripts/gate_job.py"; do
  if [ -r "$candidate" ]; then GATE_JOB="$candidate"; break; fi
done
if [ -n "$GATE_JOB" ] && ! python3 "$GATE_JOB" --help >/dev/null 2>&1; then GATE_JOB=""; fi
echo "GATE_JOB=$GATE_JOB"
```
It prints `GATE_JOB=<path>`. Shell variables do not survive between Bash calls, so substitute that absolute path literally for `<GATE_JOB>` in every later call. Every marker the runner prints is read by Worker Execution Discipline rule 8 in `.claude/commands/auto-dev.md`; read it before the first gate.

**Host gate slot.** A gate job needs nothing here: its runner waits for the host gate slot itself. Only on the fallback path (point 4), a gate marked `host_slot: true` runs as `"$PREP_PR_STATE" gate-run <gate-name>` instead of its `command`, with the same tool `timeout` (never under 200000ms) and no shell wrapper. Exit 75 with a `CW_GATE_SLOT_BUSY` line follows **Gate-slot busy exit** (`.claude/commands/auto-dev.md`, Worker Execution Discipline rule 7; read it on a busy exit, or on any other `CW_GATE_SLOT_` line at any exit code, and follow it for that line): re-issue the identical call. It is never `gate_not_run` and never a failed gate, so skip points 5 and 6 and emit no block. Before the first such gate, probe the resolved script once with `"$PREP_PR_STATE" gate-run --help >/dev/null 2>&1`. A non-zero exit means a stale install that predates `gate-run`: run that gate's `command` unslotted, add the friction line `gate_slot_unavailable: prep_pr_state.py has no gate-run (stale install)`, and never park for it.

For each gate:
1. **Start or attach:** `python3 <GATE_JOB> run --name <gate-name>`, with `<gate-name>` exactly as `detect-gates` printed it (the runner looks the command up itself). Give this call, and every poll, a Bash tool `timeout` of at least 200000 and no shell `timeout` wrapper. While it prints `CW_GATE_JOB_PENDING`, run the exact command printed after it again. A `CW_GATE_JOB_LOST` or `CW_GATE_JOB_COLLECTED` line means start again without `--job`.
2. **Verdict.** The `CW_GATE_JOB_DONE` line is the only verdict: its `exit=` is the gate's exit status. A call that printed no DONE line has no verdict, whatever its own exit status. `exit=0` is a pass (record it below); any other exit is a failure (points 5 and 6), `tree_changed=1` included. A `CW_GATE_JOB_STALE` line is not a verdict: HEAD or the tree moved while the gate ran, often from the gate's own formatter. Commit only the gate's modifications to tracked files (`git add -u`, then commit as the autofix path does in point 5) and never add an untracked file it created, then start the gate once more; a second STALE in a row for the same gate means the gate dirtied the tree, a failure (point 6).
3. **Not run.** `CW_GATE_JOB_NOT_RUN`, three errored calls in a row for this gate (rule 8), or a fallback call cut off at its tool `timeout` (point 4): nothing passed or failed. Run no later gate and do not reach Step 8. Headless: emit this block. Interactive: tell the user the gate was not run, quote the marker line, and stop.
   ```
   <<<PREP_PR_BLOCK
   reason: gate_not_run
   gate: <gate name exactly as detect-gates printed it>
   details: <the CW_GATE_JOB_NOT_RUN line, the three errors, or the fallback cut-off>; job <job id or none>; log <the log path from the last marker line, if any>
   PREP_PR_BLOCK>>>
   ```
   On the create path headless `/auto-dev-finalize` runs `/prep-pr`, and its Create-path gate-not-run classifier promotes this block to the sentinel's top-level `blocker.reason: "gate_not_run"` when the gate not being run is what stopped the run, no gate ran to completion and failed, no PR exists and the worktree is clean (it decides from those facts, not from this block's shape); otherwise it collapses to `agent_block`.
4. **Fallback.** Only when the resolver printed an empty `GATE_JOB=`, or a start call printed `CW_GATE_JOB_ERROR ... job=none` and no earlier `CW_GATE_JOB_` line in this run named a job for that gate: run the gate's `command` (a `host_slot: true` gate: **Host gate slot** above) in one foreground Bash call with the tool `timeout` 600000 and no shell wrapper, and add `gate_job_unavailable: <cause>` to the friction report (interactive: tell the user). Never park for the absence itself. Its own exit status is the verdict; a call cut off at that tool `timeout` has none and is point 3. In a subagent the cut comes earlier: `Command was moved to the background ... after running for 180s` is that cut-off on this path, so do not wait for or poll it, stop the moved task if a tool for that is available, and take point 3 (`gate_not_run`).
5. If it **fails** and has an autofix command (e.g., ruff, eslint):
   - Run the autofix command
   - Re-run the original check as a gate job to verify it passes
   - Commit autofix changes
6. If it **fails** without autofix (e.g., mypy, tsc, pytest):
   - Report the failure output
   - Ask: "Gate [name] failed. Attempt to fix, or ship anyway?"

   **Headless:** attempt a fix loop (back to Step 4 within `--max-cycles`). If
   the gate still fails after the fix loop is exhausted, emit a `HEADLESS BLOCK`
   (`gate: "Step 7 quality gate"`, `details:` the verbatim failing gate output).
   NEVER "ship anyway" — shipping past a failing quality gate violates the
   quality floor and is exactly the silent-degradation this mode forbids.

**Recording a pass.** When a gate passes (`exit=0` on its DONE line; for an autofix gate, after the autofix commit leaves the tree clean), immediately run:
```bash
"$PREP_PR_STATE" gate-pass record <gate-name>
```
It stamps the gate as passed at the current `HEAD` only if the worktree is clean; `recorded: false` is not a failure, just continue. Environment-mutating install and sync gates such as `uv sync` are never stamped, so they run on every pass; `uv run` gates are stampable. Record only a gate that actually exited 0 in this step. Never record a failed or not-run gate, and do not re-record a gate you skipped via `gate-pass check` (it is already stamped).

### Loop Control

After all gates pass:
- If review was clean (or skipped) → proceed to **Step 8**
- If fixes were applied in this cycle → loop back to **Step 4** for re-review
- Track cycle count. At `--max-cycles` (default 3):

  > "Reached maximum review cycles (N). Remaining issues: [summary]. Ship anyway, fix remaining issues, or abort?"

  Options:
  - **Ship anyway** — proceed to Step 8 with known issues
  - **Fix remaining issues** — exit /prep-pr so the AI fixes them directly, then re-run
  - **Abort** — stop entirely

  **Headless:** emit a `HEADLESS BLOCK` (`gate: "Step 7 max review cycles"`,
  `details:` the remaining-issues summary). Do NOT "ship anyway" past unresolved
  MUST_FIX issues and do NOT proceed to Step 8.

<!-- el-begin: prep-pr.clean-mode-convergence -->
<!-- el: prep-pr.clean-mode-convergence -->
### Clean-mode convergence (#2787)

Only when `cw review converge config` reports `clean`; when it reports `blocking` nothing above changes. An error from the `config` call itself follows the `converge config` error rule in `.claude/commands/auto-dev-review.md` (a context that says `clean` fails closed with a `HEADLESS BLOCK`; anything else reads as `blocking`). `/prep-pr` ignores `converge config`'s `dispatch_refusal`: it needs no ticket id or dev-queue row (its ledger is keyed by branch and it runs no confirm round), so only `/auto-dev` and `/auto-dev-review` refuse an interactive run.
- **Loop control:** the Step 7 loop continues until a clean round instead of stopping at a fixed cycle count; the resolved `--max-cycles` is a backstop only.
- **Ledger:** use `cw review converge init --no-confirm --ledger .cw/prep-pr-convergence.json --ticket-id "prep-pr:$(git branch --show-current)" ...`, with `record-round` fed the `findings` payload shape (a list of round findings, not a verdict), `--ledger .cw/prep-pr-convergence.json` on every converge call, and obey its `decision`. On `stop_not_converging` emit a `HEADLESS BLOCK` (`gate: "Step 7 review not converging"`).
- **No confirm round:** `/prep-pr` runs none (`--no-confirm`). `/auto-dev` finalize calls `/prep-pr --skip-review`, so the self-review loop and its clean mode are not engaged there at all.
- **Releasing a stop:** a `/prep-pr` stop is released by the user re-running `/prep-pr` after a change. `cw review converge operator-settle` is the dispatch orchestrator's ingress and is not part of the standalone path.
- **Final SHA:** run `cw review converge verify-tip --ledger .cw/prep-pr-convergence.json` before Step 8 ship; a non-zero exit means another round, not a ship.

<!-- el-end: prep-pr.clean-mode-convergence -->
<!-- el: prep-pr.ship -->
## Step 8: Ship

1. Commit any remaining uncommitted changes (staged autofix results, etc.)
2. Check for a project-level ship-it. **A project ship-it is a command in some
   repos and a skill in others — probe every supported layout, never just the
   command path.** A repo whose ship-it is a skill has a working ship-it; a
   single-path `test -f .claude/commands/ship-it.md` reports it missing and
   sends this step down the STOP/BLOCK branch for a repo that can ship fine.

   ```bash
   for candidate in .claude/commands/ship-it.md \
                    .claude/skills/ship-it/SKILL.md \
                    .agents/skills/ship-it/SKILL.md; do
     [ -f "$candidate" ] && echo "found $candidate -> $(cd "$(dirname "$candidate")" && pwd -P)/$(basename "$candidate")"
   done
   ```

   The resolved path is printed because `.claude/skills/ship-it` is commonly a
   symlink to `.agents/skills/ship-it` — two hits with one resolved path are
   one ship-it, not two.

   **`--skip-review` never reaches the project ship-it.** It skips only this
   command's own self-review loop (Steps 4–6). Run every pre-PR gate the
   project ship-it defines (for example a required reviewer run at the
   current HEAD) exactly as it says, in every mode including `--headless`. A
   caller's earlier review or a recorded cw review approval satisfies such a
   gate only when the project ship-it itself says so. If a gate cannot pass,
   stop (headless: `HEADLESS BLOCK`, `gate: "Step 8 ship-it: <gate name>"`)
   without creating the PR, and
   never fill in a value the ship-it copies from a gate that did not run
   (for example a risk label).

   **Ship-it gates and pushes run as gate jobs, in every mode.** Precedence
   over "exactly as it says" above: on how a call waits, this paragraph wins;
   on the gate's commands, arguments, retries, polling protocol and exit-code
   meanings, the project ship-it takes precedence. Resolve the runner with the
   Step 7 resolver fence and substitute the printed `GATE_JOB=` path
   literally. Run every `Bash` call a project ship-it pre-PR gate needs as
   `python3 <GATE_JOB> run --name ship-it-<gate> --command '<the call>'`,
   where `<gate>` is a short name for that gate (letters, digits, `.`, `_`,
   `-`). The command must be self-contained: only exported variables reach
   it, so write any value an earlier call computed into it literally. Run
   every `git push` the ship-it makes the same way with `--name push` (a
   ship-it that gives its own job form for a push, as this repo's
   `ship-it.md` Step 2 does, already follows this). Give each call and each
   poll a Bash tool `timeout` of at least 200000 and no shell `timeout`
   wrapper, never background it, and read every marker by Worker Execution
   Discipline rule 8 in `.claude/commands/auto-dev.md`. The
   `CW_GATE_JOB_DONE` line is the only verdict: its `exit=` is the call's
   exit status, which the project ship-it interprets. `CW_GATE_JOB_NOT_RUN`,
   or three errored calls in a row for one gate, means the gate was not run,
   which is not a failed gate: stop as above without creating the PR, with
   `reason: gate_not_run` and `details:` the marker line (headless:
   `HEADLESS BLOCK`, `gate: "Step 8 ship-it: <gate name>"`). For a push, first
   run the fetch-and-compare (`git fetch origin <branch>`, then
   `test "$(git rev-parse origin/<branch>)" = "$(git rev-parse HEAD)"`):
   equal means the push landed, so go on; otherwise block the same way with
   `gate: "Step 8 ship-it: push"`. Rule 8's fallback applies here too: a
   call run plainly with the tool `timeout` 600000 that is cut off there has
   no verdict and is not run, as above. In a subagent the cut comes earlier:
   `Command was moved to the background ... after running for 180s` is that
   cut-off on this path, so do not wait for or poll it, stop the moved task if
   a tool for that is available, and take the not-run outcome
   (`gate_not_run`).

   - **If a command file was found** (`.claude/commands/ship-it.md`): Read it and follow those instructions step-by-step. Execute every step that produces side effects (push, gh pr create, slack post, monitor register). Reading the file is not the same as running it.
   - **If a skill was found** (`…/skills/ship-it/SKILL.md`): invoke it with the
     `Skill` tool (`ship-it`) so its bundled `references/` load the way the
     skill expects. If this runtime has no `Skill` tool, Read the `SKILL.md`
     and follow it step-by-step, resolving its relative paths against the
     skill's own directory. Same rule as the command form: every side-effecting
     step must actually run.
   - **If both a command and a distinct skill were found**: prefer the command
     (`.claude/commands/ship-it.md`), and say in the Ship Summary which one ran
     and which was skipped.
   - **If both skill paths were found and they resolve to *different* files**
     (no symlink between them): prefer `.claude/skills/ship-it/SKILL.md` — the
     path the runtime itself loads — and name the shadowed `.agents/` copy in
     the Ship Summary. Never merge or run both.
   - **If none of the layouts matched**: **STOP.** Report (interactive: run `/setup` to create the project ship-it; headless: BLOCK for the orchestrator to do so):
     > "This project has no ship-it — probed `.claude/commands/ship-it.md`, `.claude/skills/ship-it/SKILL.md`, and `.agents/skills/ship-it/SKILL.md`. Create a project-level ship-it that knows your repo's PR conventions, branch naming, and CI setup. The generic global one was removed because it caused more problems than it solved."
     >
     > Do NOT fall back to any global ship-it. Do NOT try to create a PR yourself. A project-specific ship-it must be set up first (via `/setup`, run by the orchestrator).

**Headless:** propagate headless-ness into the delegated ship-it execution
— this is the delegation hop where the original defect surfaced.
- **If no project-level ship-it exists in any probed layout** → emit a
  `HEADLESS BLOCK` (`gate: "Step 8 ship"`, `details: "no project /ship-it"`)
  instead of the interactive STOP message. (`auto-dev-finalize.md` Step 4c's
  subagent instruction already expects and handles this specific BLOCK cause.)
  Do not emit this BLOCK on the strength of the command path alone — run the
  full probe first.
- **If it exists** → while following it step-by-step, treat the whole
  delegated run as headless: any interactive step in that file (its own
  `AskUserQuestion`, a confirmation prompt, a "proceed?" gate) converts to the
  same rule as this command — auto-resolve if the deterministic action is
  unambiguous, otherwise emit a `HEADLESS BLOCK` (`gate: "Step 8 ship-it: <that
  step>"`). A side-effecting step (push, `gh pr create`, feed/slack post,
  monitor register) must run or BLOCK — it must **never** be silently skipped.
  If the project ship-it itself accepts a `--headless`/non-interactive flag,
  pass it through.

Pass through relevant arguments when invoking the project-level ship-it:
- `--base <base>` always, with the base resolved in Step 2 (never omitted: a non-default-base row would otherwise get its PR, title range and changelog range on the default branch)
- `--draft` if the user's original arguments included it
- `--title` if provided

<!-- el: prep-pr.finalize-verify-ship-emit-summary -->
## Step 9: Finalize — Verify Ship & Emit Summary

**This step is the contract that proves /ship-it actually ran.** Do not skip it. Do not paraphrase it. Run the script. Prefer the checked-out repo copy when available (`.claude/scripts/prep_pr_finalize.py`, then `scripts/prep_pr_finalize.py` — the same layout order Step 2 uses for `prep_pr_state.py`); otherwise `~/.claude/scripts/...` is acceptable.

```bash
~/.claude/scripts/prep_pr_finalize.py verify --require-automerge
```

The script verifies:
- Branch is pushed to origin and origin SHA matches local HEAD
- A PR exists for the current branch (`gh pr view` succeeds)
- PR head SHA matches local HEAD (push and PR are in sync)
- Auto-merge is enabled (required — auto-dev relies on this) — downgraded to informational when `.claude/project-config.yaml`'s `pr.auto_merge` is explicitly `false` (e.g. no branch protection on a free plan); `prep_pr_finalize.py` itself makes this determination (#2046). An already-MERGED PR also satisfies it (a synchronous-merge ship-it, #2163); a CLOSED-unmerged PR still fails.
- Monitor registered (reported as optional unless `--require-monitor` is passed; downgraded to optional when `.claude/project-config.yaml` sets `pr.auto_merge: false`, which `prep_pr_finalize.py` determines itself (#3548))

Output is the canonical Ship Summary (markdown). For programmatic callers (e.g. /auto-dev's subagent), pass `--json`.

**If the script exits non-zero:**
- Report the failed checks verbatim to the user
- Do NOT claim success
- Diagnose: most failures mean a /ship-it sub-step was skipped (no push, no PR, no auto-merge). Re-run the missing step rather than papering over it.
<!-- el-begin: prep-pr.exception-automerge-enabled -->
<!-- el: prep-pr.exception-automerge-enabled -->
- **Exception — `automerge-enabled`:** if this check shows as optional (`○`) rather than required (`✗`) in the Ship Summary, `.claude/project-config.yaml` has declared `pr.auto_merge: false` and the script already downgraded it — this is the repo's deliberate, permanent state, not a skipped step. Do NOT run `gh pr merge --auto` in response to it: on a repo without branch protection this command merges immediately (unreviewed, without waiting for CI) rather than arming a pending merge (#2046). Only retry sub-steps behind checks still marked required (`✗`). A `○` there can also mean an active CI-evidence hold (a headless Step 7 deferred a mapped gate to CI, #3618; the PR is deliberately left unarmed): do NOT run `gh pr merge --auto` then either.
- **Headless:** after attempting the missing sub-step once, if `verify` still
  exits non-zero, emit a `HEADLESS BLOCK` (`gate: "Step 9 finalize verify"`,
  `details:` the verbatim failed checks). Never emit a Ship Summary that claims
  success when `verify` failed.

**If monitor registration is missing** (skip this step only when `.claude/project-config.yaml` sets `pr.auto_merge: false`, the repo's deliberate state, as with the `automerge-enabled` exception above; a `○` on this first run, which does not pass `--require-monitor`, does not mean the monitor was downgraded), run it now:
```bash
PR_NUMBER=$(gh pr view --json number --jq .number)
REPO=$(gh repo view --json nameWithOwner --jq .nameWithOwner)
REPO_PATH=$(git rev-parse --show-toplevel)
HEAD_SHA=$(gh pr view --json headRefOid --jq .headRefOid)

~/.claude/scripts/review_monitor.py register "$PR_NUMBER" \
  --role author \
  --repo "$REPO" \
  --repo-path "$REPO_PATH" \
  --sha "$HEAD_SHA"
```

`register` reports its own outcome: one JSON line on success (`{"registered": true, "key": "<owner/repo>#<n>", "sha": "<sha>", "updated": <bool>}`), or an `Error:` line on stderr and a non-zero exit on failure — no separate command is needed to learn whether it worked.

Then re-run finalize with `--require-monitor` as the final contract check (the script downgrades it to optional on a repo with `pr.auto_merge: false`, where no monitor is registered; skip registration there if the check shows `○`).

## Step 10: Clean Up

Before removing the state file, read any recorded gate skips:
```bash
"$PREP_PR_STATE" status
```

Remove the state file:
```bash
"$PREP_PR_STATE" clean
```

Print the Ship Summary from Step 9 as the final message. Add cycle-level context above it:
- Total review-fix cycles completed
- Findings found and fixed
- Quality gate results (all pass / with exceptions)
- Gate skips: for each entry in `gate_skips` from `status`, one line `<gate> skipped: already passed at <sha> (<count>x)`; omit when the list is empty

---

<!-- el-end: prep-pr.exception-automerge-enabled -->
<!-- el: prep-pr.loop-termination-conditions -->
## Loop Termination Conditions

1. **Clean review + gates pass** → ship
2. **Max cycles reached** → surface to user
3. **User aborts** at any interaction point
4. **User ships anyway** despite remaining issues
5. **Unresolvable scope creep** → user declines to continue
6. **Headless `HEADLESS BLOCK`** → an interactive gate could not be auto-resolved (conditions 3–5 have no interactive equivalent in headless mode; they collapse to a block or a deterministic action per each step's **Headless:** override)

## Notes

- State persists in `.claude/prep-pr-state.json` (scope snapshots, gate-pass stamps and recorded gate skips) — cleaned up in Step 10
- This skill is ecosystem-agnostic: gate detection adapts to Python, Node, Rust, and Go projects
- Each review-fix cycle captures a scope snapshot for creep monitoring
- Never amend commits. Each fix gets its own commit.
- A project-level ship-it is required — there is no global fallback. It may be a command (`.claude/commands/ship-it.md`) or a skill (`.claude/skills/ship-it/SKILL.md`, `.agents/skills/ship-it/SKILL.md`)
- `--headless` (see **Headless Mode**) is set by `auto-dev-finalize.md` Step 4c for the headless `/auto-dev` pipeline. It replaces every `AskUserQuestion` gate with a deterministic action or a `HEADLESS BLOCK`; nothing side-effecting is ever silently skipped.
