---
description: "Ship the current branch as a PR with auto-merge enabled (claude-workspace project ship-it)"
argument-hint: "[--base <branch>] [--title <value>]"
allowed-tools: ["Bash", "Read", "Write"]
project-scope: true
---

# Ship It (claude-workspace)

Project-level ship-it for the `claude-workspace` (cw) repo. Runs after `/prep-pr` finishes its self-review and quality gates. Creates a PR, enables auto-merge, registers a monitor, and runs the finalize verification.

**Arguments:** "$ARGUMENTS"

Quality gates (ruff/mypy/pytest) are handled by `/prep-pr` Step 7 — do not re-run them here. This file covers push, PR creation, auto-merge, monitor registration, and finalize only.

---

<!-- el-begin: ship-it.parse-arguments -->
<!-- el: ship-it.parse-arguments -->
## Step 1: Parse arguments

Set `BASE` from `--base <branch>` if provided in `$ARGUMENTS`, reading only the text before `--title` (a title may quote `--base`; `/prep-pr` always passes `--title` last, so the title runs to the end of the string). When `--base` is absent, use the repository default branch: the name `git symbolic-ref --short refs/remotes/origin/HEAD` prints with its leading `origin/` removed. When that is also empty, BLOCK with "pass --base": never assume a branch name. This fence also writes the resolved value to `.cw/ship-it-base`. Shell variables do not survive between Bash calls, so every later fence that uses `${BASE}` begins with the re-derivation block below (it reads that file and fails loudly if the value is missing, never running on an empty base). Extract `--title <value>` into `EXPLICIT_TITLE` if provided:

```bash
BASE=$(printf '%s' "$ARGUMENTS" | sed -n -e 's/^--title .*//' -e 's/ --title .*//' -e 's/.*--base \([^ ]*\).*/\1/p')
[ -n "$BASE" ] || BASE=$(git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's|^origin/||')
if [ -z "$BASE" ]; then
  echo "BLOCK: no base branch: --base was not given and origin/HEAD is not set. Pass --base <branch>." >&2
  exit 1
fi
mkdir -p .cw && printf '%s\n' "$BASE" > .cw/ship-it-base
EXPLICIT_TITLE=""
if printf '%s' "$ARGUMENTS" | grep -qE '(^| )--title '; then
  EXPLICIT_TITLE=${ARGUMENTS#*--title }
fi
```

<!-- el-end: ship-it.parse-arguments -->
<!-- el-begin: ship-it.confirm-branch-is-pushed -->
<!-- el: ship-it.confirm-branch-is-pushed -->
## Step 2: Confirm branch is pushed

```bash
GATE_JOB=""
for candidate in .claude/scripts/gate_job.py scripts/gate_job.py "$HOME/.claude/scripts/gate_job.py"; do
  if [ -r "$candidate" ]; then GATE_JOB="$candidate"; break; fi
done
if [ -n "$GATE_JOB" ] && ! python3 "$GATE_JOB" --help >/dev/null 2>&1; then GATE_JOB=""; fi
echo "GATE_JOB=$GATE_JOB"
BRANCH=$(git branch --show-current)
# #3222: an opt-in pre-push hook (diff-cover, ~13 min) runs after git has opened
# its ssh connection; an idle connection is dropped. Add a keepalive only when
# nothing else configures ssh for this push, and only for an ssh remote.
REMOTE_URL=$(git remote get-url --push origin 2>/dev/null)
case "$REMOTE_URL" in
  ssh://*) SSH_HOST=${REMOTE_URL#ssh://}; SSH_HOST=${SSH_HOST%%/*}; SSH_HOST=${SSH_HOST%%:*} ;;
  *://*)   SSH_HOST="" ;;
  *@*:*)   SSH_HOST=${REMOTE_URL%%:*} ;;
  *)       SSH_HOST="" ;;
esac
if [ -n "$SSH_HOST" ] && [ -z "${GIT_SSH_COMMAND:-}" ] && [ -z "${GIT_SSH:-}" ] \
   && [ -z "$(git config --get core.sshCommand)" ] \
   && [ "$(ssh -G "$SSH_HOST" 2>/dev/null | awk '$1=="serveraliveinterval"{print $2}')" = "0" ]; then
  export GIT_SSH_COMMAND="ssh -o ServerAliveInterval=20 -o ServerAliveCountMax=6"
fi
if [ -n "$GATE_JOB" ]; then
  python3 "$GATE_JOB" run --name push --command "git push -u origin $(printf '%q' "$BRANCH") 2>&1"
else
  git push -u origin "$BRANCH" 2>&1
fi
```

The push runs as a gate job, which has no time limit (Worker Execution Discipline rule 8 in `.claude/commands/auto-dev.md`): the job inherits the keepalive export above. Give the call, and every poll it asks for, a Bash tool `timeout` of at least 200000. Exit 75 from this fence is not a push failure: it comes with a `CW_GATE_JOB_` marker line that says what to run next (for `CW_GATE_JOB_PENDING`, run the printed command again). The `CW_GATE_JOB_DONE` line is the only verdict; at this push site its `exit=`, or a `CW_GATE_JOB_STALE` line's, is the push's exit status. On exit 0, confirm the push landed:

```bash
BRANCH=$(git branch --show-current)
git fetch origin "$BRANCH"
test "$(git rev-parse origin/"$BRANCH")" = "$(git rev-parse HEAD)"
```

Before any new push start (after a LOST, COLLECTED or STALE line or an errored call), and on `CW_GATE_JOB_NOT_RUN`, run that fetch-and-compare first: equal means the push landed, so go on to Step 3 with no second push. `CW_GATE_JOB_NOT_RUN` with `origin/<branch>` still behind: BLOCK with `reason: gate_not_run`, `gate: "Step 8 ship-it: push"` and the marker line in `details`, and create no PR. Only an empty `GATE_JOB=` line, or a start call that printed `CW_GATE_JOB_ERROR ... job=none` with no earlier line naming a job, allows a plain push: the empty line takes the `else` branch by itself, and after `job=none` run `git push -u origin "$(git branch --show-current)" 2>&1` on its own, with the Bash tool `timeout` 600000.

The keepalive export is skipped when any ssh setting already exists (`GIT_SSH_COMMAND`, `GIT_SSH`, `core.sshCommand`, or a user `ssh -G` `serveraliveinterval` other than 0). It is a no-op for non-ssh remotes and for workers with no pre-push hook. It never changes the force-push rule. A user-less scp-style remote (`example.test:o/r.git`) is not recognized and gets no automatic keepalive; the `~/.ssh/config` stanza in CLAUDE.md covers that case.

If push fails (e.g., diverged), BLOCK and park for the orchestrator — never force-push from here. A force-push of a cw-owned branch is the orchestrator's, after its evidence checks (ADR-0020).

<!-- el-end: ship-it.confirm-branch-is-pushed -->
<!-- el-begin: ship-it.create-pr -->
<!-- el: ship-it.create-pr -->
## Step 3: Create the PR

Read the latest commit message and recent commits to draft a PR title + body.

```bash
BASE=$(cat .cw/ship-it-base 2>/dev/null); : "${BASE:?BLOCK: no base branch recorded in .cw/ship-it-base; re-run Step 1 with --base <branch>}"
RANGE_BODY=$(git log --format='- %s' "origin/${BASE}..HEAD")

# Tier 1: Explicit --title override (passed from /prep-pr --title)
LAST_RESORT_TITLE=""
if [ -n "$EXPLICIT_TITLE" ]; then
  TITLE="$EXPLICIT_TITLE"
else
  # Tier 2: chore(release) commit always wins outright — a release branch's
  # docs(...)/other fixup commits must never out-rank the version-bump
  # commit itself, regardless of commit order (#1531)
  TITLE=$(git log --reverse --format='%s' "origin/${BASE}..HEAD" \
    | grep -E '^chore\(release\):' \
    | head -1)

  if [ -z "$TITLE" ]; then
    # Tier 3: First substantive conventional-commit (excludes chore/style/revert/test/docs)
    TITLE=$(git log --reverse --format='%s' "origin/${BASE}..HEAD" \
      | grep -E '^(feat|fix|refactor|build|perf|ci)(\(.*\))?:' \
      | head -1)
  fi

  if [ -z "$TITLE" ]; then
    # Tier 4: First test/docs conventional-commit (test/docs-only branches)
    TITLE=$(git log --reverse --format='%s' "origin/${BASE}..HEAD" \
      | grep -E '^(test|docs)(\(.*\))?:' \
      | head -1)
  fi

  if [ -z "$TITLE" ]; then
    # Tier 5: Ticket title fallback (reuses existing CLOSES_TRAILER jq/cw-context pattern)
    if [ -f .claude/cw-context.json ]; then
      TICKET_ID=$(jq -r '.ticket_id // empty' .claude/cw-context.json 2>/dev/null)
      if printf '%s' "$TICKET_ID" | grep -qE '^[0-9]+$'; then
        TITLE=$(gh issue view "$TICKET_ID" --json title -q .title | cut -c1-72)
      fi
    fi
  fi

  if [ -z "$TITLE" ]; then
    # Tier 6: Last resort — HEAD subject (pre-fix behavior)
    TITLE=$(git log --format='%s' -1)
    LAST_RESORT_TITLE=true
  fi
fi
```

Build a `Closes #<n>` trailer when this is an orchestrated run (#491). `cw`
drops the ticket id in `.claude/cw-context.json` for every auto-dev worktree, so
read it from there — no branch-name parsing. Only emit the trailer for a
GitHub-numeric id (so the PR auto-closes the issue and feeds the
`closedByPullRequestsReferences` linkage that reconcile/doctor merged-detection
keys on). Interactive runs (no `cw-context.json`) and Linear ids (closed via
Linear status, not GitHub) get no trailer:

```bash
CLOSES_TRAILER=""
if [ -f .claude/cw-context.json ]; then
  TICKET_ID=$(jq -r '.ticket_id // empty' .claude/cw-context.json 2>/dev/null)
  if printf '%s' "$TICKET_ID" | grep -qE '^[0-9]+$'; then
    CLOSES_TRAILER="Closes #${TICKET_ID}"
    if grep -qxF '**PR link:** refs' .cw/plan.md 2>/dev/null; then
      CLOSES_TRAILER="Refs #${TICKET_ID}"
    fi
  fi
fi
```

The plan line `**PR link:** refs` is for a ticket that must stay open after this PR
merges. It must be the whole line.

When `.cw/plan.md` has a `## PR Description Notes` section, print it so it can go into
the PR body:

```bash
sed -n '/^## PR Description Notes$/,/^## /{/^## /!p;}' .cw/plan.md 2>/dev/null
```

Echo each variable's final state so it lands in the agent's context before it's used to compose the PR body:

```bash
echo "RANGE_BODY: $RANGE_BODY"
echo "CLOSES_TRAILER: $CLOSES_TRAILER"
echo "LAST_RESORT_TITLE: $LAST_RESORT_TITLE"
```

<!-- el-end: ship-it.create-pr -->
<!-- el-begin: ship-it.changelog-gate-compliance -->
<!-- el: ship-it.changelog-gate-compliance -->
## Step 3a: Changelog Gate Compliance

`.github/workflows/changelog-gate.yml` fails a PR whose title starts with
`feat(` or `fix(` **and** whose diff touches `src/`, unless the diff also
updates `CHANGELOG.md` or the PR carries the `no-changelog` label. Match these
conditions exactly — do not widen to `refactor(`/`chore(`/`docs(`/`test(`/
`ci(` titles; the workflow's own comments call the `refactor(` case an
accepted false negative, and adding a changelog entry or label for those
titles would be noise the gate was deliberately designed not to demand.

```bash
BASE=$(cat .cw/ship-it-base 2>/dev/null); : "${BASE:?BLOCK: no base branch recorded in .cw/ship-it-base; re-run Step 1 with --base <branch>}"
CHANGED_FILES=$(git diff --name-only "origin/${BASE}...HEAD")

GATE_FIRES=false
if printf '%s' "$TITLE" | grep -qE '^(feat|fix)\('; then
  if printf '%s\n' "$CHANGED_FILES" | grep -q '^src/'; then
    GATE_FIRES=true
  fi
fi
EXTRA_LABEL_ARGS=""
```

- **`GATE_FIRES=false`** — do nothing. Do not add a CHANGELOG entry or a
  label; the gate does not apply here and either would be noise.
- **`GATE_FIRES=true` and `CHANGED_FILES` already lists `CHANGELOG.md`** —
  already satisfied, proceed to PR creation.
- **`GATE_FIRES=true` and no `CHANGELOG.md` change yet** — choose one.
  Default to option 1; option 2 must be a deliberate call, not the default:

  1. **Add a real `[Unreleased]` entry (default).** Edit `CHANGELOG.md`'s
     `## [Unreleased]` section, under `### Added` (for a `feat(` title) or
     `### Fixed` (for a `fix(` title) — create the subsection heading
     directly under `## [Unreleased]` if it doesn't already exist there
     (the file does not enforce a strict subsection order — e.g. today's
     `## [Unreleased]` lists `### Fixed` before `### Changed`). Match the
     file's existing bullet format exactly:
     ```
     - **<Short, user-facing summary> (#<ticket number>):** <1-3 sentence
       description of the change and why a user/operator would care.>
     ```
     Use `$TICKET_ID` (already resolved above for `CLOSES_TRAILER`) for the
     parenthetical when non-empty; omit the parenthetical otherwise. Commit
     the entry as its own commit — never amend — before creating the PR:
     ```bash
     git add CHANGELOG.md
     git commit -m "docs(changelog): <one-line summary>"
     BASE=$(cat .cw/ship-it-base 2>/dev/null); : "${BASE:?BLOCK: no base branch recorded in .cw/ship-it-base}"
     CHANGED_FILES=$(git diff --name-only "origin/${BASE}...HEAD")
     ```
  2. **Escape hatch: `no-changelog` label** — only when the change genuinely
     has nothing user-visible to document (an internal guard, a test-only
     surface, or a `fix(`/`feat(`-titled change with no observable behavior
     change). This is a deliberate judgment call, not a default:
     ```bash
     gh label create "no-changelog" \
       --description "PR intentionally ships without a CHANGELOG entry" \
       --color "ededed" || true
     EXTRA_LABEL_ARGS="--label no-changelog"
     ```

Author the fully-rendered PR body via the **Write tool** — see CLAUDE.md's **Agent File Operations** rule — to `.cw/pr-body.md`, substituting the `$RANGE_BODY` / `$CLOSES_TRAILER` / `$LAST_RESORT_TITLE` values echoed above into this template. `$PLAN_PR_NOTES` is the plan's `## PR Description Notes` section printed above, under a `## Notes` heading; leave it out when the plan has none:

```markdown
## Summary

$RANGE_BODY

## Test plan

- [ ] ruff check — zero violations
- [ ] mypy — zero type errors
- [ ] pytest — 100% pass rate
- [ ] No regressions in dispatch, reconcile, or other affected modules

$PLAN_PR_NOTES

${CLOSES_TRAILER}
${LAST_RESORT_TITLE:+
> Title derived from HEAD commit — verify it is correct.
}🤖 Shipped via /prep-pr + project /ship-it
```

Then create the PR with `gh pr create`:

```bash
BASE=$(cat .cw/ship-it-base 2>/dev/null); : "${BASE:?BLOCK: no base branch recorded in .cw/ship-it-base}"
gh pr create \
  --base "$BASE" \
  --head "$BRANCH" \
  --title "$TITLE" \
  ${EXTRA_LABEL_ARGS} \
  --body-file .cw/pr-body.md
```

If PR creation fails, BLOCK with the `gh` error verbatim.

<!-- el-end: ship-it.changelog-gate-compliance -->
<!-- el-begin: ship-it.enable-auto-merge -->
<!-- el: ship-it.enable-auto-merge -->
## Step 4: Enable auto-merge

```bash
PR_NUMBER=$(gh pr view --json number -q .number)
REPO_ROOT=$(git rev-parse --show-toplevel)
HEAD_SHA=$(git rev-parse HEAD)
if [ -f "$REPO_ROOT/.claude/scripts/prep_pr_finalize.py" ]; then
  FINALIZE="$REPO_ROOT/.claude/scripts/prep_pr_finalize.py"
else
  FINALIZE="$HOME/.claude/scripts/prep_pr_finalize.py"
fi
if "$FINALIZE" check-automerge-allowed --repo-path "$REPO_ROOT"; then
  ARM_JSON=$("$FINALIZE" arm-automerge "$PR_NUMBER" --repo-path "$REPO_ROOT" --head-sha "$HEAD_SHA")
  arm_status=$?
  echo "$ARM_JSON"
  # 0 armed/merged | 1 failed after bounded retries | 2 invocation error | 3 seam refused
  case "$arm_status" in
    0) ;;
    3) echo "Auto-merge disabled via .claude/project-config.yaml (pr.auto_merge: false) — leaving PR #$PR_NUMBER open for manual merge." ;;
    1) echo "BLOCK: gh pr merge --auto failed after bounded retries for PR #$PR_NUMBER (arm-automerge exit 1): see gh_stderr in the JSON above (empty means gh exited 0 but autoMergeRequest read back null)" >&2; exit 1 ;;
    *) echo "BLOCK: arm-automerge invocation error (exit $arm_status, not a gh failure): not retried" >&2; exit 1 ;;
  esac
else
  GATE_STATUS=$?
  if [ "$GATE_STATUS" -ne 1 ]; then
    echo "Auto-merge gate failed unexpectedly (exit $GATE_STATUS) — BLOCK." >&2
    exit 1
  fi
  echo "Auto-merge disabled via .claude/project-config.yaml (pr.auto_merge: false) — leaving PR #$PR_NUMBER open for manual merge."
fi
```

`arm-automerge` retries `gh pr merge --auto --squash` with bounded linear backoff (4 attempts) and reads `autoMergeRequest` back instead of trusting gh's exit code (#2576). When it exits non-zero, BLOCK with the wording for its exit code:

- Exit 1: `BLOCK: gh pr merge --auto failed after bounded retries for PR #<N> (arm-automerge exit 1): <gh_stderr verbatim from the JSON, or 'none -- gh exited 0 but autoMergeRequest read back null'>`
- Exit 2 (`arm_status` 2): `BLOCK: arm-automerge invocation error (exit 2, not a gh failure): <stderr>` (never retried; usually a stale `prep_pr_finalize.py` copy lacking the subcommand)

If the Bash call running the block above is itself denied by the auto-mode permission classifier (#2625), the call never ran and has no `arm_status`, so the ladder cannot see it. BLOCK with `BLOCK: arm-automerge blocked by the auto-mode permission classifier: <verbatim denial>`, naming PR #<N> (from Step 3's `gh pr create` output) as open with auto-merge not armed. No retry, no direct `gh pr merge`. The `case` ladder above is unchanged.

`--head-sha` is the local `HEAD` just pushed; `arm-automerge` passes it to `gh pr merge --match-head-commit`, tying the arm to that verified SHA at arm time (closing the verify-to-arm window). If the PR head differs, gh refuses, `arm-automerge` exits 1 and its `gh_stderr` carries gh's message: BLOCK with it verbatim, never treat it as a skip.

Exit 2 from `check-automerge-allowed` or `arm-automerge` can also mean `.claude/project-config.yaml` exists but `pr.auto_merge` cannot be determined (fail closed): no `gh pr merge` call was made and the stderr names the reason, so quote it in the BLOCK.

If `check-automerge-allowed` permits arming and `arm-automerge` exits 1 after its bounded retries, BLOCK with the wording above — the PR exists but auto-merge isn't on; don't silently leave it unset. Quote the JSON `gh_stderr` verbatim; when it is empty, say gh exited 0 but `autoMergeRequest` read back null. Exit 2 is an invocation error, not a gh failure: BLOCK with the invocation-error wording and do not retry. Exit 3 means the script itself saw `pr.auto_merge: false`: leave PR #$PR_NUMBER open and do not BLOCK. If `check-automerge-allowed` reports disallowed, this is expected, deliberate repo state, not a failure — do not BLOCK.

A refusal is not a gh failure: when the exit-1 JSON's `gh_stderr` begins with `changelog_merge_freeze:`, `attempts` is `0` and no `gh pr merge` call was made, because merging this PR into the latest `origin/<base>` would put its CHANGELOG entry inside a released `## [X.Y.Z]` section (a release was cut after the PR last went green). BLOCK with that `gh_stderr` verbatim; it names the repair, `cw worktree changelog-sync --base <base>`, which the caller runs once before pushing plainly and re-running this step. Never edit the released section by hand and never force-push.

<!-- el-end: ship-it.enable-auto-merge -->
<!-- el-begin: ship-it.register-pr-monitor -->
<!-- el: ship-it.register-pr-monitor -->
## Step 5: Register PR monitor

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

On success `register` prints one JSON line (`{"registered": true, "key": "<owner/repo>#<n>", "sha": "<sha>", "updated": <bool>}`); on failure it prints an `Error:` line to stderr and exits non-zero. The call is self-confirming — no separate command is needed to learn whether it worked.

If registration fails, report the error but do not block — monitor is advisory. If `/prep-pr` Step 9 requires it via `--require-monitor`, it will catch the gap and retry.

<!-- el-end: ship-it.register-pr-monitor -->
<!-- el-begin: ship-it.run-finalize-verification -->
<!-- el: ship-it.run-finalize-verification -->
## Step 6: Run finalize verification

This is the contract that proves /ship-it actually completed its side effects. /prep-pr will re-run this and require the JSON to show `status: "ok"` and a non-null `pr_number`.

```bash
~/.claude/scripts/prep_pr_finalize.py verify --require-automerge --json
```

Print the JSON output verbatim — do not summarize.

If the script exits non-zero, BLOCK with the JSON. Do not paper over failures.

---

<!-- el-end: ship-it.run-finalize-verification -->
<!-- el: ship-it.failure-modes -->
## Failure modes

- **Push fails (diverged):** BLOCK for the orchestrator to rebase or merge `<base>` first.
- **PR creation fails:** BLOCK with the `gh` error verbatim.
- **Auto-merge enable fails:** BLOCK — the PR exists but auto-merge isn't on; don't silently leave it unset.
- **Finalize verification fails:** BLOCK with the JSON; do not paper over.

No fallbacks. No silent retries. Errors surface to the user via /prep-pr's BLOCK handling.
